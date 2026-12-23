import os
from PIL import Image, ImageOps, ImageSequence, UnidentifiedImageError
from flask import Blueprint, abort, render_template, request, jsonify, redirect, url_for, session, current_app, flash, has_app_context, has_request_context
from app.models import Produto, ProdutoImagem, Usuario, Pedido, CarrinhoVisitante, CheckoutIdempotencia, Admin, Visita, ImagemSite, ImportacaoEstoque, ConfiguracaoLoja, EstoqueMovimento, preco_com_acrescimo, preco_final_com_desconto, recalcular_total_pedido, taxa_excursao_centavos
from app import db
from flask_login import login_user, logout_user, login_required, current_user
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
import mercadopago
from sqlalchemy import and_, case, event, or_, text, String
from sqlalchemy.orm import Session, joinedload, load_only, selectinload
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
import requests
import json
import re
import math
import secrets
import hashlib
import unicodedata
import threading
import time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import wraps
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from urllib.parse import urlparse

main_bp = Blueprint('main', __name__)
ADMIN_PANEL_CACHE_TTL_SECONDS = 60
ADMIN_PANEL_CACHE_EXTENSION_KEY = 'admin_panel_response_cache'
VALOR_MINIMO_ATACADO = 330.00
TEMPO_INATIVIDADE_CARRINHO_MINUTOS = 45
CHAVE_SESSAO_CARRINHO_VISITANTE = 'carrinho_visitante_token'
CHAVE_NOME_CARRINHO_VISITANTE = 'carrinho_visitante_nome'
CHAVE_WHATSAPP_CARRINHO_VISITANTE = 'carrinho_visitante_whatsapp'
TIPOS_FRETE_CHECKOUT = {
    'excursão': 'Excursão',
    'retirada em surubim': 'Retirada em Surubim',
    'outro': 'Outro',
    'correios': 'Correios',
}
DDDS_BRASIL = {
    '11', '12', '13', '14', '15', '16', '17', '18', '19',
    '21', '22', '24', '27', '28',
    '31', '32', '33', '34', '35', '37', '38',
    '41', '42', '43', '44', '45', '46', '47', '48', '49',
    '51', '53', '54', '55',
    '61', '62', '63', '64', '65', '66', '67', '68', '69',
    '71', '73', '74', '75', '77', '79',
    '81', '82', '83', '84', '85', '86', '87', '88', '89',
    '91', '92', '93', '94', '95', '96', '97', '98', '99',
}
STATUS_PEDIDO_EDITAVEIS = {'ABERTO', 'PAGAMENTO', 'PAGO', 'SEPARACAO'}
STATUS_PEDIDOS_PAGOS = ('PAGO', 'SEPARACAO', 'ENVIADO', 'CONCLUIDO')
FUSO_RECIFE = ZoneInfo('America/Recife')
FUSO_UTC = timezone.utc
PAPEIS_ADMIN = {'admin', 'vendedora'}
ROTAS_VENDEDORA = {
    'main.admin_dashboard',
    'main.api_admin_pedidos',
    'main.api_admin_detalhe_pedido',
    'main.api_admin_carrinhos_abandonados',
    'main.api_admin_editar_pedido',
    'main.api_admin_buscar_produtos',
    'main.api_admin_marcar_lembrete_carrinho_enviado',
    'main.api_admin_recuperar_carrinho_abandonado',
    'main.api_admin_atualizar_status_pedido',
    'main.api_admin_marcar_separacao_em_lote',
    'main.api_admin_concluir_pedidos_em_lote',
    'main.api_admin_confirmar_pagamento_pedido',
    'main.api_admin_verificar_pagamento_pedido',
    'main.api_admin_editar_pedido',
    'main.api_admin_cancelar_pedido',
    'main.api_admin_excluir_pedido',
    'main.api_admin_produtos',
    'main.api_gerar_etiqueta',
}


def _admin_panel_cache():
    return current_app.extensions.setdefault(
        ADMIN_PANEL_CACHE_EXTENSION_KEY,
        {'entries': {}, 'lock': threading.RLock()},
    )


def _get_admin_panel_cache(key):
    cache = _admin_panel_cache()
    with cache['lock']:
        entrada = cache['entries'].get(key)
        if not entrada:
            return None
        expiracao, dados = entrada
        if expiracao <= time.monotonic():
            del cache['entries'][key]
            return None
        return dados


def _set_admin_panel_cache(key, dados):
    cache = _admin_panel_cache()
    agora = time.monotonic()
    with cache['lock']:
        cache['entries'] = {
            chave: entrada
            for chave, entrada in cache['entries'].items()
            if entrada[0] > agora
        }
        cache['entries'][key] = (agora + ADMIN_PANEL_CACHE_TTL_SECONDS, dados)


def _invalidar_cache_painel(app):
    cache = app.extensions.get(ADMIN_PANEL_CACHE_EXTENSION_KEY)
    if cache:
        with cache['lock']:
            cache['entries'].clear()


@event.listens_for(Session, 'before_flush')
def _marcar_cache_painel_para_invalidacao(session_db, flush_context, instances):
    modelos_painel = (
        Pedido,
        CarrinhoVisitante,
        Produto,
        ProdutoImagem,
        Usuario,
        EstoqueMovimento,
    )
    if any(
        isinstance(objeto, modelos_painel)
        for conjunto in (session_db.new, session_db.dirty, session_db.deleted)
        for objeto in conjunto
    ):
        if has_app_context():
            session_db.info['admin_panel_cache_app'] = current_app._get_current_object()


@event.listens_for(Session, 'after_commit')
def _invalidar_cache_painel_apos_commit(session_db):
    app = session_db.info.pop('admin_panel_cache_app', None)
    if app is not None:
        _invalidar_cache_painel(app)


@event.listens_for(Session, 'after_rollback')
def _limpar_invalidacao_painel_apos_rollback(session_db):
    session_db.info.pop('admin_panel_cache_app', None)


def tipo_acesso_admin_atual():
    if not session.get('admin_logado'):
        return None
    admin_id = session.get('admin_id')
    if admin_id is None:
        return 'admin'
    admin = db.session.get(Admin, admin_id)
    return admin.tipo_acesso if admin else None


def role_required(*papeis):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if not session.get('admin_logado'):
                if request.path.startswith('/api/admin/'):
                    return jsonify({"sucesso": False, "mensagem": "Não autorizado."}), 403
                return redirect(url_for('main.admin_login'))
            if tipo_acesso_admin_atual() not in papeis:
                abort(403)
            return view(*args, **kwargs)
        return wrapped
    return decorator


@main_bp.before_request
def restringir_rotas_admin_por_perfil():
    if not (request.path == '/admin' or request.path.startswith('/api/admin/')):
        return None
    if not session.get('admin_logado'):
        return None
    tipo_acesso = tipo_acesso_admin_atual()
    if tipo_acesso == 'admin':
        return None
    if tipo_acesso == 'vendedora' and request.endpoint in ROTAS_VENDEDORA:
        if request.endpoint == 'main.admin_dashboard' and request.args.get('pagina') != 'pedidos':
            return redirect(url_for('main.admin_dashboard', pagina='pedidos'))
        return None
    if request.path.startswith('/api/admin/'):
        return jsonify({"sucesso": False, "mensagem": "Acesso não autorizado para este perfil."}), 403
    if tipo_acesso not in PAPEIS_ADMIN:
        abort(403)
    return redirect(url_for('main.admin_dashboard', pagina='pedidos'))


def recife_para_utc(data):
    return data.replace(tzinfo=FUSO_RECIFE).astimezone(FUSO_UTC).replace(tzinfo=None)


def utc_para_recife(data):
    if data.tzinfo is None:
        data = data.replace(tzinfo=FUSO_UTC)
    return data.astimezone(FUSO_RECIFE)


def data_local_recife(data):
    return utc_para_recife(data).date()


def prazo_pagamento_pedido(pedido):
    if pedido.pix_expira_em:
        expiracao = pedido.pix_expira_em
        if expiracao.tzinfo is None:
            return expiracao.replace(tzinfo=FUSO_UTC)
        return expiracao.astimezone(FUSO_UTC)
    ultima_atividade = ultima_atividade_pedido(pedido)
    if ultima_atividade.tzinfo is None:
        ultima_atividade = ultima_atividade.replace(tzinfo=FUSO_UTC)
    else:
        ultima_atividade = ultima_atividade.astimezone(FUSO_UTC)
    return ultima_atividade + timedelta(minutes=TEMPO_INATIVIDADE_CARRINHO_MINUTOS)


def ultima_atividade_pedido(pedido):
    return pedido.ultima_atividade_cliente_em or pedido.data_atualizacao or pedido.criado_em


def pedido_prazo_pagamento_expirado(pedido, agora=None):
    if pedido.status in STATUS_PEDIDOS_PAGOS or pedido.forma_pagamento == 'CARTAO_WHATSAPP':
        return False
    if pedido.payment_id and not pedido.pix_expira_em:
        return False
    return (agora or datetime.now(FUSO_UTC)) >= prazo_pagamento_pedido(pedido)


def limites_periodo_requisicao():
    if request.args.get('periodo') == 'tudo':
        return None, None, None
    inicio_raw = request.args.get('inicio', '').strip()
    fim_raw = request.args.get('fim', '').strip()
    if not inicio_raw and not fim_raw:
        return None, None, None
    if not inicio_raw or not fim_raw:
        return None, None, 'Informe a data inicial e final do período.'
    try:
        inicio_data = datetime.strptime(inicio_raw, '%Y-%m-%d').date()
        fim_data = datetime.strptime(fim_raw, '%Y-%m-%d').date()
    except ValueError:
        return None, None, 'Informe datas válidas para o período.'
    if inicio_data > fim_data:
        return None, None, 'A data inicial não pode ser posterior à data final.'
    inicio = recife_para_utc(datetime.combine(inicio_data, datetime.min.time()))
    fim_exclusivo = recife_para_utc(datetime.combine(fim_data + timedelta(days=1), datetime.min.time()))
    return inicio, fim_exclusivo, None


def data_dentro_periodo(data, inicio, fim_exclusivo):
    return bool(data and (inicio is None or data >= inicio) and (fim_exclusivo is None or data < fim_exclusivo))


def item_pedido_para_painel(item):
    campos = ('id', 'nome', 'cor', 'tamanho', 'quantidade', 'preco', 'codigo', 'referencia')
    item_resumido = {campo: item[campo] for campo in campos if campo in item}
    if 'preco' in item and 'quantidade' in item:
        try:
            preco = Decimal(str(item['preco'] or 0))
            quantidade = int(item['quantidade'] or 0)
            if not preco.is_finite() or preco < 0 or quantidade < 0:
                raise ValueError('Valores inválidos para subtotal do item.')
            preco_centavos = (preco * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP)
            item_resumido['subtotal'] = float(preco_centavos * quantidade / 100)
        except (InvalidOperation, TypeError, ValueError, OverflowError):
            if has_app_context():
                current_app.logger.warning(
                    'Não foi possível calcular o subtotal de um item no painel.',
                    exc_info=True,
                )
    return item_resumido


def data_referencia_pedido(pedido):
    if pedido.status in STATUS_PEDIDOS_PAGOS:
        return pedido.data_pagamento or pedido.data_atualizacao
    return pedido.data_atualizacao


def garantir_numero_separacao(pedido):
    if pedido.numero_separacao is None:
        maior_numero = db.session.query(db.func.max(Pedido.numero_separacao)).scalar() or 0
        pedido.numero_separacao = int(maior_numero) + 1
    return pedido.numero_separacao

def compras_ativas():
    configuracao = db.session.get(ConfiguracaoLoja, 'compras_ativas')
    return configuracao.valor if configuracao else True


def hash_token_carrinho_visitante(criar=False):
    token = session.get(CHAVE_SESSAO_CARRINHO_VISITANTE)
    if not token and criar:
        token = secrets.token_urlsafe(32)
        session[CHAVE_SESSAO_CARRINHO_VISITANTE] = token
    return hashlib.sha256(token.encode()).hexdigest() if token else None


def identificar_carrinho_visitante(usuario):
    token_hash = hash_token_carrinho_visitante()
    if not token_hash:
        return
    carrinho_visitante = CarrinhoVisitante.query.filter_by(session_token_hash=token_hash).first()
    if carrinho_visitante and carrinho_visitante.status == 'ABERTO':
        agora = datetime.utcnow()
        ultima_atividade = (
            carrinho_visitante.ultima_atividade_cliente_em
            or carrinho_visitante.data_atualizacao
            or carrinho_visitante.criado_em
        )
        if ultima_atividade <= agora - timedelta(minutes=TEMPO_INATIVIDADE_CARRINHO_MINUTOS):
            carrinho_visitante.status = 'ABANDONADO'
        else:
            carrinho_visitante.nome_cliente = usuario.nome
            carrinho_visitante.whatsapp = re.sub(r'\D', '', usuario.whatsapp or '') or None
            carrinho_visitante.data_atualizacao = agora


def converter_carrinho_visitante(pedido=None):
    token_hash = hash_token_carrinho_visitante()
    if not token_hash:
        return
    carrinho_visitante = CarrinhoVisitante.query.filter_by(session_token_hash=token_hash).first()
    if carrinho_visitante and carrinho_visitante.status == 'ABERTO':
        carrinho_visitante.status = 'CONVERTIDO'
        if pedido:
            carrinho_visitante.pedido_id = pedido.id
        carrinho_visitante.data_atualizacao = datetime.utcnow()


def limpar_carrinhos_visitantes_expirados():
    limite = datetime.utcnow() - timedelta(minutes=TEMPO_INATIVIDADE_CARRINHO_MINUTOS)
    expirados = CarrinhoVisitante.query.filter(
        CarrinhoVisitante.status == 'ABERTO',
        db.func.coalesce(
            CarrinhoVisitante.ultima_atividade_cliente_em,
            CarrinhoVisitante.data_atualizacao,
            CarrinhoVisitante.criado_em,
        ) <= limite,
    ).all()
    for carrinho_visitante in expirados:
        carrinho_visitante.status = 'ABANDONADO'
    if expirados:
        db.session.commit()


def validar_identificacao_cliente(nome, telefone):
    nome_limpo = re.sub(r'\s+', ' ', str(nome or '').strip())
    telefone_formatado = str(telefone or '').strip()
    if len(nome_limpo) < 2 or len(nome_limpo) > 100:
        return None, None, 'Informe seu nome completo (mínimo de 2 caracteres).'
    if not re.fullmatch(r'\(\d{2}\)\s9\s\d{4}-\d{4}', telefone_formatado):
        return None, None, 'Informe um WhatsApp válido no formato (DDD) 9 0000-0000.'
    digitos = re.sub(r'\D', '', telefone_formatado)
    if len(digitos) != 11 or digitos[:2] not in DDDS_BRASIL or digitos[2] != '9':
        return None, None, 'Informe um WhatsApp válido no formato (DDD) 9 0000-0000.'
    return nome_limpo, digitos, None


def formatar_whatsapp_cliente(telefone):
    digitos = re.sub(r'\D', '', str(telefone or ''))
    if len(digitos) != 11:
        return ''
    return f'({digitos[:2]}) {digitos[2]} {digitos[3:7]}-{digitos[7:]}'


CATEGORIAS_PRODUTO = {
    'acessorios': 'Acessórios',
    'blusas-casacos': 'Blusas/Casacos',
    'calca': 'Calça',
    'conjunto-calca-top-estampado': 'Conjunto Calça e Top Estampado',
    'conjunto-calca-top-liso': 'Conjunto Calça e Top Liso',
    'short-top': 'Short e Top',
    'linha-premium': 'Linha Premium',
    'macacao': 'Macacão',
    'macaquinho': 'Macaquinho',
    'short': 'Short',
    'short-saia': 'Short/Saia',
    'top': 'Top',
    'vestido-fitness': 'Vestido Fitness',
}
EXTENSOES_IMAGEM = {'.jpg', '.jpeg', '.png', '.webp', '.gif'}
LIMITE_LARGURA_IMAGEM_UPLOAD = 1080
ITENS_POR_PAGINA_VITRINE = 16
LIMITE_DESTAQUES_PROMOCAO = 8

CORES_HEX = {
    'açaí': '#59213c', 'amarelo manteiga': '#f2df9b', 'azul': '#2456a6', 'azul bebê': '#a8d6ee',
    'azul marinho': '#172b4d', 'azul neblina': '#a9c5d6', 'azul royal': '#2450bd', 'azul turquesa': '#27a9b5',
    'bege': '#d8c3a5', 'bordô': '#702637', 'branco': '#f8f8f5', 'caramelo': '#a9663d', 'cacau': '#684b3c',
    'cinza': '#858585', 'fúcsia': '#d21a79', 'grafite': '#45464b', 'laranja': '#e77832', 'lilás': '#b8a2cf',
    'marrom': '#593d32', 'marsala': '#713947', 'mostarda': '#bd941e', 'nude': '#c8a68d', 'office white': '#f4f1e9',
    'pink cereja': '#c51e62', 'preto': '#1c1c1a', 'rosa bebê': '#f0c5d1', 'rosa pink': '#df4e92',
    'rosa quente': '#df5a83', 'rosé': '#d99aa5', 'telha': '#a94e3b', 'terracota': '#b75b45', 'uva': '#54284f',
    'verde': '#5b865d', 'verde água': '#8bc9b5', 'verde jade': '#3c9b79', 'verde limão': '#93b83e',
    'verde militar': '#536247', 'verde musgo': '#626b43', 'vinho': '#692d3c', 'roxo': '#683f78',
}


def normalizar_cor(cor):
    if not isinstance(cor, str):
        return None
    cor = re.sub(r'\s+', ' ', cor.strip())
    if not cor:
        return None
    return cor[:50]


def cor_para_hex(cor):
    if not isinstance(cor, str):
        return '#8b8b8b'
    cor = cor.strip()
    if re.fullmatch(r'#[0-9a-fA-F]{6}', cor):
        return cor
    return CORES_HEX.get(cor.casefold(), '#8b8b8b')


def nome_cor(cor):
    if not isinstance(cor, str) or not cor.strip():
        return 'Cor não definida'
    cor = cor.strip()
    if re.fullmatch(r'#[0-9a-fA-F]{6}', cor):
        nome = next((nome for nome, hex_cor in CORES_HEX.items() if hex_cor.casefold() == cor.casefold()), None)
        return nome.title() if nome else f'Personalizada ({cor})'
    return cor


def categoria_por_nome(nome):
    if not isinstance(nome, str) or not nome.strip():
        return None
    texto = unicodedata.normalize('NFKD', nome.casefold())
    texto = ''.join(caractere for caractere in texto if not unicodedata.combining(caractere))
    palavras = re.sub(r'[^a-z0-9]+', ' ', texto).split()
    termos = set(palavras)
    if not termos:
        return None

    if 'premium' in termos:
        return 'linha-premium'

    calca = bool(termos.intersection({'calca', 'legging', 'leggings'}))
    top = bool(termos.intersection({'top', 'tops'}))
    short = bool(termos.intersection({'short', 'shorts'}))
    saia = 'saia' in termos

    if 'macacao' in termos:
        return 'macacao'
    if calca and top:
        return 'conjunto-calca-top-estampado' if any(palavra.startswith('estamp') for palavra in termos) else 'conjunto-calca-top-liso'
    if short and saia:
        return 'short-saia'
    if short and top:
        return 'short-top'
    if 'macaquinho' in termos:
        return 'macaquinho'
    if 'macacao' in termos:
        return 'macacao'
    if 'vestido' in termos:
        return 'vestido-fitness'
    if termos.intersection({'blusa', 'blusas', 'casaco', 'casacos', 'jaqueta', 'moletom'}):
        return 'blusas-casacos'
    if saia and short:
        return 'short-saia'
    if calca:
        return 'calca'
    if top:
        return 'top'
    if short:
        return 'short'
    if termos.intersection({'acessorio', 'acessorios', 'tiara'}):
        return 'acessorios'
    return None


def categoria_para_exibicao(produto):
    if produto.categoria in CATEGORIAS_PRODUTO:
        return produto.categoria
    categoria_inferida = categoria_por_nome(produto.nome)
    return categoria_inferida if categoria_inferida in CATEGORIAS_PRODUTO else ''


def categoria_selecionada(valor, nome_produto=''):
    categoria = str(valor or '').strip().casefold()
    if categoria:
        if categoria not in CATEGORIAS_PRODUTO:
            raise ValueError('Selecione uma categoria válida para o produto.')
        return categoria
    categoria_inferida = categoria_por_nome(nome_produto)
    return categoria_inferida if categoria_inferida in CATEGORIAS_PRODUTO else None


def link_whatsapp_cliente(numero):
    telefone = re.sub(r'\D', '', str(numero or ''))
    if len(telefone) in (10, 11):
        telefone = f'55{telefone}'
    if len(telefone) not in (12, 13) or not telefone.startswith('55'):
        return None
    return f'https://wa.me/{telefone}'


def normalizar_tipo_frete(valor, fallback='Correios'):
    if not isinstance(valor, str):
        return fallback
    return TIPOS_FRETE_CHECKOUT.get(valor.strip().casefold(), fallback)


def formatar_reais(valor):
    valor_decimal = Decimal(str(valor or 0)).quantize(
        Decimal('0.01'),
        rounding=ROUND_HALF_UP,
    )
    return f'{valor_decimal:.2f}'.replace('.', ',')


def chave_cor(cor):
    nome = nome_cor(cor)
    if nome.startswith('Personalizada ('):
        return str(cor).strip().casefold()
    return nome.casefold()


def deduplicar_itens_por_variacao(itens):
    itens_unicos = {}
    for indice, item in enumerate(itens):
        if not isinstance(item, dict):
            itens_unicos[('item-invalido', indice)] = item
            continue
        try:
            produto_id = int(item.get('id'))
        except (TypeError, ValueError):
            itens_unicos[('item-invalido', indice)] = item
            continue
        chave = (
            produto_id,
            chave_cor(item.get('cor')),
            str(item.get('tamanho') or '').strip().casefold(),
        )
        itens_unicos[chave] = item
    return list(itens_unicos.values())


def referencia_em_uso(codigo, ignorar_id=None):
    codigo_normalizado = str(codigo or '').strip().casefold()
    if not codigo_normalizado:
        return False
    if db.engine.dialect.name == 'postgresql':
        db.session.execute(
            text('SELECT pg_advisory_xact_lock(hashtext(:codigo))'),
            {'codigo': codigo_normalizado},
        )
    consulta = Produto.query.filter(db.func.lower(db.func.trim(Produto.codigo)) == codigo_normalizado)
    if ignorar_id is not None:
        consulta = consulta.filter(Produto.id != ignorar_id)
    return consulta.first() is not None


def variantes_com_cor_hex(variantes):
    return [{**variante, 'cor_hex': cor_para_hex(variante.get('cor')), 'cor_nome': nome_cor(variante.get('cor'))} for variante in variantes]


def imagem_disponivel(caminho):
    if not isinstance(caminho, str) or not caminho.strip() or os.path.isabs(caminho):
        return False
    raiz_estatica = os.path.abspath(current_app.static_folder)
    caminho_arquivo = os.path.abspath(os.path.join(raiz_estatica, caminho))
    if os.path.commonpath((raiz_estatica, caminho_arquivo)) != raiz_estatica:
        return False
    return os.path.isfile(caminho_arquivo)


def imagem_hero_otimizada(caminho):
    base, _ = os.path.splitext(caminho)
    for variante in ('hero', 'gallery'):
        otimizada = f'{base}.{variante}.webp'
        if imagem_disponivel(otimizada):
            return otimizada
    return caminho


@main_bp.app_context_processor
def fornecer_variantes_imagem():
    def imagem_variacao(caminho, variante):
        base, extensao = os.path.splitext(caminho)
        if extensao.lower() == '.gif':
            return caminho
        return f'{base}.{variante}.webp'

    return {
        'imagem_variacao': imagem_variacao,
        'cor_hex': cor_para_hex,
        'nome_cor': nome_cor,
        'variantes_do_produto': variantes_do_produto,
        'variantes_para_venda': variantes_para_venda,
        'variantes_com_cor_hex': variantes_com_cor_hex,
        'imagem_disponivel': imagem_disponivel,
    }

# ==========================================
# GARI DE ESTOQUE (LIMPADOR AUTOMÁTICO)
# ==========================================
def limpar_carrinhos_abandonados():
    limite = datetime.utcnow() - timedelta(minutes=TEMPO_INATIVIDADE_CARRINHO_MINUTOS)
    expirados = Pedido.query.filter(
        Pedido.status.in_(('ABERTO', 'PAGAMENTO')),
        db.func.coalesce(
            Pedido.ultima_atividade_cliente_em,
            Pedido.data_atualizacao,
            Pedido.criado_em,
        ) <= limite,
        Pedido.forma_pagamento != 'CARTAO_WHATSAPP',
        Pedido.payment_id.is_(None),
    ).all()

    try:
        for pedido in expirados:
            itens = json.loads(pedido.itens or '[]')
            for item in itens:
                produto = db.session.get(Produto, item.get('id'))
                if not produto:
                    raise ValueError(
                        f"Produto {item.get('id')} não encontrado "
                        f"no pedido {pedido.id}."
                    )

                resultado = atualizar_estoque_variante(
                    produto,
                    item.get('cor'),
                    item.get('tamanho'),
                    int(item.get('quantidade') or 0),
                    origem='PEDIDO',
                    motivo='Pedido cancelado após expiração',
                    pedido_id=pedido.id,
                    usuario_id=pedido.usuario_id,
                )
                if resultado is None:
                    raise ValueError(
                        f"Variação não encontrada para o produto "
                        f"{produto.codigo or produto.id} "
                        f"({item.get('cor')}, {item.get('tamanho')})."
                    )

            pedido.status = 'CANCELADO'

        if expirados:
            db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            'Falha ao expirar pedidos não pagos após 45 minutos de inatividade.'
        )
        raise


def _cancelar_cobranca_pix_mercadopago(payment_id):
    try:
        resposta = consultar_pagamento_mercadopago(payment_id)
        if resposta.status_code != 200:
            current_app.logger.error(
                'Mercado Pago retornou HTTP %s ao verificar a cobrança Pix %s para expiração.',
                resposta.status_code,
                payment_id,
            )
            return None
        pagamento = resposta.json()
    except (requests.RequestException, RuntimeError, ValueError):
        current_app.logger.exception(
            'Não foi possível verificar a cobrança Pix %s antes da expiração.',
            payment_id,
        )
        return None

    if not isinstance(pagamento, dict):
        current_app.logger.error(
            'Resposta inválida ao verificar a cobrança Pix %s antes da expiração.',
            payment_id,
        )
        return None
    status = str(pagamento.get('status') or '').casefold()
    if status == 'approved':
        return pagamento
    if status in {'cancelled', 'rejected', 'refunded', 'charged_back'}:
        return pagamento
    if status not in {'pending', 'in_process'}:
        current_app.logger.warning(
            'Cobrança Pix %s não expirada: estado remoto não reconhecido (%s).',
            payment_id,
            status or 'ausente',
        )
        return None

    access_token = os.environ.get('MERCADO_PAGO_ACCESS_TOKEN') or current_app.config.get(
        'MERCADO_PAGO_ACCESS_TOKEN', ''
    )
    access_token = str(access_token or '').strip()
    if not access_token:
        current_app.logger.error(
            'Mercado Pago não configurado; cobrança Pix %s não foi expirada.',
            payment_id,
        )
        return None

    try:
        resposta_cancelamento = requests.put(
            f'https://api.mercadopago.com/v1/payments/{payment_id}',
            headers={
                'Authorization': f'Bearer {access_token}',
                'Content-Type': 'application/json',
            },
            json={'status': 'cancelled'},
            timeout=3,
        )
        if resposta_cancelamento.status_code not in (200, 201):
            current_app.logger.warning(
                'Mercado Pago retornou HTTP %s ao cancelar a cobrança Pix %s; '
                'o pedido permanecerá ativo até confirmar o estado remoto.',
                resposta_cancelamento.status_code,
                payment_id,
            )
            return None
        pagamento_cancelado = resposta_cancelamento.json()
    except (requests.RequestException, ValueError):
        current_app.logger.exception(
            'Não foi possível cancelar a cobrança Pix %s no Mercado Pago.',
            payment_id,
        )
        return None

    if not isinstance(pagamento_cancelado, dict):
        return None
    status_cancelado = str(pagamento_cancelado.get('status') or '').casefold()
    if status_cancelado == 'approved':
        return pagamento_cancelado
    if status_cancelado in {'cancelled', 'rejected', 'refunded', 'charged_back'}:
        return pagamento_cancelado
    current_app.logger.warning(
        'Cancelamento da cobrança Pix %s sem estado terminal confirmado (%s); '
        'o pedido permanecerá ativo.',
        payment_id,
        status_cancelado or 'ausente',
    )
    return None


def expirar_pedidos_nao_pagos(pedido_id=None, limite=1, force=False):
    agora = datetime.utcnow()
    cache = current_app.extensions.setdefault(
        'pix_expiration_sweeper',
        {'last_run': 0.0, 'last_attempts': {}, 'lock': threading.Lock()},
    )
    if pedido_id is None and not force:
        with cache['lock']:
            if time.monotonic() - cache['last_run'] < 120:
                return 0
            cache['last_run'] = time.monotonic()
    elif pedido_id is not None and not force:
        with cache['lock']:
            agora_monotonico = time.monotonic()
            ultimo_tentativa = cache['last_attempts'].get(pedido_id, 0)
            if agora_monotonico - ultimo_tentativa < 60:
                return 0
            cache['last_attempts'][pedido_id] = agora_monotonico

    consulta = Pedido.query.filter(
        Pedido.status == 'PAGAMENTO',
        Pedido.forma_pagamento == 'MERCADO_PAGO',
        Pedido.payment_id.isnot(None),
        Pedido.pix_ativo.is_(True),
        Pedido.pix_expira_em.isnot(None),
        Pedido.pix_expira_em <= agora,
    )
    if pedido_id is not None:
        consulta = consulta.filter(Pedido.id == pedido_id)
    pedidos_expirados = consulta.order_by(Pedido.pix_expira_em.asc(), Pedido.id.asc()).limit(
        max(1, min(int(limite), 5))
    ).all()

    expirados = 0
    for pedido_candidato in pedidos_expirados:
        estado_remoto = _cancelar_cobranca_pix_mercadopago(pedido_candidato.payment_id)
        if not estado_remoto:
            continue
        if estado_remoto.get('status') == 'approved':
            confirmar_pagamento_mercadopago(estado_remoto, pedido_candidato.payment_id)
            with cache['lock']:
                cache['last_attempts'].pop(pedido_candidato.id, None)
            continue

        try:
            pedido = Pedido.query.filter_by(id=pedido_candidato.id).with_for_update().populate_existing().first()
            if (
                not pedido
                or pedido.status in STATUS_PEDIDOS_PAGOS
                or pedido.status != 'PAGAMENTO'
                or pedido.forma_pagamento != 'MERCADO_PAGO'
                or pedido.payment_id != pedido_candidato.payment_id
                or not pedido.pix_ativo
            ):
                continue

            itens = json.loads(pedido.itens or '[]')
            if not isinstance(itens, list) or any(not isinstance(item, dict) for item in itens):
                raise ValueError(f'Itens inválidos no pedido Pix {pedido.id}.')
            for item in itens:
                produto = db.session.get(Produto, item.get('id'))
                if not produto:
                    raise ValueError(
                        f"Produto {item.get('id')} não encontrado no pedido Pix {pedido.id}."
                    )
                resultado = atualizar_estoque_variante(
                    produto,
                    item.get('cor'),
                    item.get('tamanho'),
                    int(item.get('quantidade') or 0),
                    origem='PEDIDO',
                    motivo='Devolução de estoque após expiração do Pix',
                    pedido_id=pedido.id,
                    usuario_id=pedido.usuario_id,
                )
                if resultado is None:
                    raise ValueError(
                        f"Variação indisponível no pedido Pix {pedido.id} "
                        f"({item.get('cor')}, {item.get('tamanho')})."
                    )

            pedido.status = 'EXPIRADO'
            pedido.pix_ativo = False
            pedido.pix_expirado_em = agora
            pedido.data_atualizacao = agora
            db.session.commit()
            expirados += 1
            with cache['lock']:
                cache['last_attempts'].pop(pedido.id, None)
        except Exception:
            db.session.rollback()
            current_app.logger.exception(
                'Falha ao expirar pedido Pix %s; o pedido e o estoque foram preservados.',
                pedido_candidato.id,
            )
    return expirados


def salvar_imagens_produto(produto, arquivos):
    arquivos_validos = validar_arquivos_imagem(arquivos)
    if not arquivos_validos:
        return

    ordem = max((imagem.ordem for imagem in produto.imagens), default=-1) + 1
    for arquivo in arquivos_validos:
        filename = secure_filename(arquivo.filename)
        if not filename:
            continue
        nome_unico = f'{datetime.utcnow().strftime("%Y%m%d%H%M%S%f")}_{filename}'
        save_path = os.path.join(current_app.config['UPLOAD_FOLDER'], nome_unico)
        os.makedirs(os.path.dirname(save_path), exist_ok=True)
        save_path = salvar_imagem_otimizada(arquivo, save_path, os.path.splitext(filename)[1].lower())
        caminho = f'uploads/{os.path.basename(save_path)}'
        if not produto.imagem_url or produto.imagem_url == 'img/default.jpg':
            produto.imagem_url = caminho
        else:
            db.session.add(ProdutoImagem(produto=produto, imagem_url=caminho, ordem=ordem))
            ordem += 1


def imagem_produto_para_url(imagem):
    if isinstance(imagem, dict):
        return imagem.get('url') or imagem.get('imagem_url')
    return imagem

def salvar_arquivo_imagem(arquivo):
    validar_arquivos_imagem([arquivo])
    filename = secure_filename(arquivo.filename)
    extensao = os.path.splitext(filename)[1].lower()
    nome_unico = f'{datetime.utcnow().strftime("%Y%m%d%H%M%S%f")}_{filename}'
    save_path = os.path.join(current_app.config['UPLOAD_FOLDER'], nome_unico)
    os.makedirs(os.path.dirname(save_path), exist_ok=True)
    save_path = salvar_imagem_otimizada(arquivo, save_path, extensao)
    return f'uploads/{os.path.basename(save_path)}'


def validar_arquivos_imagem(arquivos):
    arquivos_validos = [arquivo for arquivo in arquivos if arquivo and arquivo.filename]
    for arquivo in arquivos_validos:
        filename = secure_filename(arquivo.filename)
        extensao = os.path.splitext(filename)[1].lower()
        if not filename or extensao not in EXTENSOES_IMAGEM:
            raise ValueError('Envie somente imagens JPG, JPEG, PNG, WEBP ou GIF.')
        try:
            arquivo.stream.seek(0)
            with Image.open(arquivo.stream) as imagem:
                imagem.verify()
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as erro:
            raise ValueError(f'O arquivo {filename} não contém uma imagem válida.') from erro
        finally:
            arquivo.stream.seek(0)
    return arquivos_validos


def salvar_imagem_otimizada(arquivo, save_path, extensao):
    if extensao == '.gif':
        with Image.open(arquivo.stream) as imagem:
            informacoes = imagem.info.copy()
            quadros = []
            duracoes = []
            for quadro in ImageSequence.Iterator(imagem):
                quadro = ImageOps.exif_transpose(quadro.copy())
                if quadro.width > LIMITE_LARGURA_IMAGEM_UPLOAD:
                    altura = max(1, round(quadro.height * LIMITE_LARGURA_IMAGEM_UPLOAD / quadro.width))
                    quadro = quadro.resize(
                        (LIMITE_LARGURA_IMAGEM_UPLOAD, altura),
                        Image.Resampling.LANCZOS,
                    )
                quadros.append(quadro)
                duracoes.append(quadro.info.get('duration', informacoes.get('duration', 100)))
            quadros[0].save(
                save_path,
                'GIF',
                save_all=len(quadros) > 1,
                append_images=quadros[1:],
                duration=duracoes if len(quadros) > 1 else duracoes[0],
                loop=informacoes.get('loop', 0),
                optimize=True,
                disposal=2,
            )
        return save_path

    with Image.open(arquivo.stream) as imagem:
        imagem = ImageOps.exif_transpose(imagem)
        if imagem.width > LIMITE_LARGURA_IMAGEM_UPLOAD:
            altura = max(1, round(imagem.height * LIMITE_LARGURA_IMAGEM_UPLOAD / imagem.width))
            imagem = imagem.resize(
                (LIMITE_LARGURA_IMAGEM_UPLOAD, altura),
                Image.Resampling.LANCZOS,
            )
        if extensao == '.png':
            save_path = f'{os.path.splitext(save_path)[0]}.webp'
            modo = 'RGBA' if 'A' in imagem.getbands() or 'transparency' in imagem.info else 'RGB'
            imagem.convert(modo).save(save_path, 'WEBP', quality=82, method=6)
        elif extensao in {'.jpg', '.jpeg'}:
            imagem.convert('RGB').save(save_path, 'JPEG', quality=82, optimize=True, progressive=True)
        elif extensao == '.webp':
            modo = 'RGBA' if 'A' in imagem.getbands() or 'transparency' in imagem.info else 'RGB'
            imagem.convert(modo).save(save_path, 'WEBP', quality=82, method=6)

    gerar_variantes_imagem(save_path)
    return save_path

def gerar_variantes_imagem(caminho):
    with Image.open(caminho) as origem:
        imagem = ImageOps.exif_transpose(origem)
        modo = 'RGBA' if 'A' in imagem.getbands() or 'transparency' in imagem.info else 'RGB'
        imagem = imagem.convert(modo)

        galeria = imagem.copy()
        galeria.thumbnail((960, 960), Image.Resampling.LANCZOS)
        galeria.save(f'{os.path.splitext(caminho)[0]}.gallery.webp', 'WEBP', quality=82, method=6)

        miniatura = imagem.copy()
        miniatura.thumbnail((180, 220), Image.Resampling.LANCZOS)
        miniatura.save(f'{os.path.splitext(caminho)[0]}.thumb.webp', 'WEBP', quality=72, method=5)

IMAGENS_SITE_PADRAO = {
    'banner_hero': ('Banner principal', 'img/banner_hero1.jpeg'),
    'banner_hero_2': ('Banner principal - imagem 2', 'img/banner_macaquinho.jpeg'),
    'banner_hero_3': ('Banner principal - imagem 3', 'img/banner_lounge.jpeg'),
    'banner_promise': ('Banner da seção de qualidade', 'img/banner_macaquinho.jpeg'),
    'banner_macaquinho': ('Banner de macaquinhos', 'img/banner_macaquinho.jpeg'),
    'banner_lounge': ('Banner da linha casual', 'img/banner_lounge.jpeg'),
    'categoria_conjuntos': ('Categoria conjuntos', 'img/cat_conjuntos.jpeg'),
    'categoria_leggings': ('Categoria leggings', 'img/cat_leggings.jpeg'),
    'categoria_casacos': ('Categoria casacos', 'img/cat_casacos.jpeg'),
    'categoria_tops': ('Categoria tops', 'img/cat_tops.jpeg'),
}

def garantir_imagens_site():
    alterado = False
    imagens = {imagem.chave: imagem for imagem in ImagemSite.query.all()}
    for chave, (nome, imagem_url) in IMAGENS_SITE_PADRAO.items():
        if chave not in imagens:
            imagem = ImagemSite(chave=chave, nome=nome, imagem_url=imagem_url)
            db.session.add(imagem)
            imagens[chave] = imagem
            alterado = True
    imagens_site = {chave: imagem.imagem_url for chave, imagem in imagens.items()}
    if alterado:
        db.session.commit()
    return imagens_site

def preco_tamanho(produto, tamanho):
    return getattr(produto, f'preco_{tamanho.lower()}', None) or produto.preco

def grade_do_produto(produto):
    return produto.grade_config

def variantes_do_produto(produto):
    return [
        {
            **variante,
            'tamanhos': [
                {**tamanho, 'preco': float(tamanho.get('preco') or produto.preco)}
                for tamanho in variante.get('tamanhos', [])
            ],
        }
        for variante in produto.variantes_config
    ]


def precos_para_venda(produto, preco_base):
    preco_original = preco_com_acrescimo(preco_base)
    return {
        'preco_original': preco_original,
        'preco': produto.preco_com_desconto(preco_base),
    }


def estoque_total_produto(produto):
    return sum(
        int(tamanho.get('estoque') or 0)
        for variante in variantes_do_produto(produto)
        for tamanho in variante.get('tamanhos', [])
    )


def variantes_para_venda(produto):
    return [
        {
            **variante,
            'tamanhos': [
                {
                    **tamanho,
                    **precos_para_venda(produto, tamanho['preco']),
                }
                for tamanho in variante.get('tamanhos', [])
            ],
        }
        for variante in variantes_do_produto(produto)
    ]


def peso_total_carrinho(carrinho, peso_por_produto):
    if not isinstance(carrinho, list) or not carrinho:
        raise ValueError('Adicione produtos ao pedido antes de calcular o frete.')
    peso_total = 0
    for item in carrinho:
        try:
            quantidade = int(item.get('quantidade', 0))
        except (AttributeError, TypeError, ValueError) as erro:
            raise ValueError('A quantidade de um produto é inválida.') from erro
        if quantidade <= 0:
            raise ValueError('A quantidade de um produto é inválida.')
        produto_id = item.get('id')
        produto = db.session.get(Produto, produto_id) if produto_id is not None else None
        peso_unitario = produto.peso_gramas if produto and produto.peso_gramas else peso_por_produto
        peso_total += quantidade * peso_unitario
    return peso_total


def ler_medidas_produto(formulario):
    medidas = {}
    for campo, rotulo in (
        ('comprimento_cm', 'Comprimento'),
        ('largura_cm', 'Largura'),
        ('altura_cm', 'Altura'),
    ):
        valor = formulario.get(campo)
        if valor in (None, ''):
            medidas[campo] = None
            continue
        try:
            numero = float(valor)
        except (TypeError, ValueError) as erro:
            raise ValueError(f'{rotulo} deve ser informado em centímetros.') from erro
        if not math.isfinite(numero) or numero <= 0:
            raise ValueError(f'{rotulo} deve ser maior que zero.')
        medidas[campo] = numero

    dimensoes_preenchidas = sum(medidas[campo] is not None for campo in ('comprimento_cm', 'largura_cm', 'altura_cm'))
    if dimensoes_preenchidas not in (0, 3):
        raise ValueError('Preencha comprimento, largura e altura juntos ou deixe todas as dimensões vazias.')

    valor_peso = formulario.get('peso_gramas')
    if valor_peso in (None, ''):
        medidas['peso_gramas'] = None
    else:
        try:
            peso = int(valor_peso)
        except (TypeError, ValueError) as erro:
            raise ValueError('Peso deve ser informado em gramas inteiras.') from erro
        if peso <= 0:
            raise ValueError('Peso deve ser maior que zero.')
        medidas['peso_gramas'] = peso
    return medidas


def nome_usuario_movimento_estoque(origem, usuario_id=None):
    if str(origem or '').upper() == 'PEDIDO':
        return 'PEDIDO'
    admin_id = session.get('admin_id')
    admin = db.session.get(Admin, admin_id) if admin_id is not None else None
    if admin:
        return admin.email
    usuario = db.session.get(Usuario, usuario_id) if usuario_id is not None else None
    if usuario:
        return usuario.nome
    if current_user.is_authenticated:
        return current_user.nome
    return 'SISTEMA'


def registrar_movimento_estoque(
    produto,
    cor='GERAL',
    nome_tamanho='GERAL',
    delta=0,
    origem='PEDIDO',
    motivo=None,
    pedido_id=None,
    usuario_id=None,
    estoque_anterior=None,
    estoque_novo=None,
):
    if produto is None or delta == 0:
        return None
    delta = int(delta)
    origem_normalizada = str(origem or 'PEDIDO').upper()
    nome_usuario = nome_usuario_movimento_estoque(origem_normalizada, usuario_id)
    descricao = (
        f"FOI REMOVIDO {abs(delta)} REFERENTE AO PEDIDO DE ID: {pedido_id}"
        if delta < 0 and origem_normalizada == 'PEDIDO' and pedido_id is not None
        else f"ESTOQUE ALTERADO DE {estoque_anterior} PARA {estoque_novo} ({delta:+d})"
    )
    if motivo:
        descricao = f'{descricao}. {str(motivo).strip()}'
    tipo = 'SAIDA' if delta < 0 else 'ENTRADA'
    agora = datetime.utcnow()
    movimento = EstoqueMovimento(
        produto_id=produto.id,
        pedido_id=pedido_id,
        usuario_id=usuario_id,
        cor=str(cor or 'GERAL')[:80],
        tamanho=str(nome_tamanho or 'GERAL')[:50],
        quantidade=abs(delta),
        tipo=tipo,
        origem=origem_normalizada,
        motivo=(motivo or '').strip()[:200] or None,
        data_movimento=agora,
        descricao=descricao[:255],
        usuario=nome_usuario[:120],
        estoque_anterior=estoque_anterior,
        qtde_alterada=delta,
        estoque_novo=estoque_novo,
        data_criacao=agora,
    )
    db.session.add(movimento)
    return movimento


def atualizar_estoque_variante(produto, cor, nome_tamanho, delta, origem='PEDIDO', motivo=None, pedido_id=None, usuario_id=None):
    variantes = variantes_do_produto(produto)
    for variante in variantes:
        mesma_cor = chave_cor(variante.get('cor')) == chave_cor(cor)
        if mesma_cor:
            for tamanho in variante.get('tamanhos', []):
                if str(tamanho.get('nome') or '').strip().casefold() == str(nome_tamanho or '').strip().casefold():
                    estoque_anterior = int(tamanho.get('estoque', 0))
                    tamanho['estoque'] = max(0, estoque_anterior + int(delta))
                    qtde_alterada = tamanho['estoque'] - estoque_anterior
                    produto.variantes = json.dumps(variantes, ensure_ascii=False)
                    registrar_movimento_estoque(
                        produto,
                        cor,
                        nome_tamanho,
                        qtde_alterada,
                        origem=origem,
                        motivo=motivo,
                        pedido_id=pedido_id,
                        usuario_id=usuario_id,
                        estoque_anterior=estoque_anterior,
                        estoque_novo=tamanho['estoque'],
                    )
                    return tamanho['estoque']
    return None

def atualizar_estoque_grade(produto, nome_tamanho, delta):
    grade = grade_do_produto(produto)
    for tamanho in grade:
        if tamanho['nome'].casefold() == str(nome_tamanho).casefold():
            tamanho['estoque'] = max(0, int(tamanho.get('estoque', 0)) + delta)
            produto.grade = json.dumps(grade, ensure_ascii=False)
            return tamanho['estoque']
    return None


def registrar_alteracoes_estoque_variantes(produto, variantes_anteriores, variantes_novas, origem='AJUSTE_ADMIN'):
    def mapear_estoques(variantes):
        resultado = {}
        for variante in variantes or []:
            cor = str(variante.get('cor') or 'GERAL')
            for tamanho in variante.get('tamanhos', []):
                nome_tamanho = str(tamanho.get('nome') or '').strip()
                if nome_tamanho:
                    resultado[(chave_cor(cor), nome_tamanho.casefold())] = {
                        'cor': cor,
                        'tamanho': nome_tamanho,
                        'estoque': int(tamanho.get('estoque') or 0),
                    }
        return resultado

    antigos = mapear_estoques(variantes_anteriores)
    novos = mapear_estoques(variantes_novas)
    for chave in antigos.keys() | novos.keys():
        anterior = antigos.get(chave)
        novo = novos.get(chave)
        if anterior is None:
            anterior = {'cor': novo['cor'], 'tamanho': novo['tamanho'], 'estoque': 0}
        if novo is None:
            novo = {'cor': anterior['cor'], 'tamanho': anterior['tamanho'], 'estoque': 0}
        delta = novo['estoque'] - anterior['estoque']
        if delta:
            registrar_movimento_estoque(
                produto,
                cor=novo['cor'],
                nome_tamanho=novo['tamanho'],
                delta=delta,
                origem=origem,
                motivo='Ajuste manual do administrador',
                estoque_anterior=anterior['estoque'],
                estoque_novo=novo['estoque'],
            )


def pedido_atual_do_usuario(usuario_id):
    pedido = Pedido.query.filter_by(usuario_id=usuario_id).order_by(Pedido.data_atualizacao.desc(), Pedido.id.desc()).first()
    if pedido and pedido.status in {'ABERTO', 'PAGAMENTO', 'ABANDONADO', 'CANCELADO', 'EXPIRADO'}:
        return pedido
    return None

def reativar_pedido_abandonado(pedido, itens, origem='PEDIDO'):
    reservas = {}
    for item in itens:
        produto = db.session.get(Produto, item.get('id'))
        if not produto:
            return f"O produto {item.get('nome', '')} não está mais cadastrado."
        if not produto.ativo:
            return f"O produto '{produto.nome}' está inativo e não pode ser recuperado."
        variante = next((variante for variante in variantes_do_produto(produto) if chave_cor(variante.get('cor')) == chave_cor(item.get('cor'))), None)
        tamanho = next((tamanho for tamanho in (variante or {}).get('tamanhos', []) if tamanho.get('nome', '').casefold() == str(item.get('tamanho', '')).casefold()), None)
        if not tamanho:
            return f"A variação {item.get('nome', '')} ({item.get('cor')}, {item.get('tamanho')}) não está mais disponível."
        try:
            quantidade = int(item.get('quantidade') or 0)
        except (TypeError, ValueError):
            return f"A quantidade de {produto.nome} ({item.get('cor')}, {item.get('tamanho')}) é inválida."
        if quantidade <= 0:
            return f"A quantidade de {produto.nome} ({item.get('cor')}, {item.get('tamanho')}) é inválida."
        chave = (produto.id, chave_cor(item.get('cor')), str(item.get('tamanho', '')).casefold())
        reserva = reservas.setdefault(chave, {'produto': produto, 'cor': item.get('cor'), 'tamanho': item.get('tamanho'), 'quantidade': 0})
        reserva['quantidade'] += quantidade

    for reserva in reservas.values():
        variante = next((variante for variante in variantes_do_produto(reserva['produto']) if chave_cor(variante.get('cor')) == chave_cor(reserva['cor'])), None)
        tamanho = next((tamanho for tamanho in (variante or {}).get('tamanhos', []) if tamanho.get('nome', '').casefold() == str(reserva['tamanho']).casefold()), None)
        if not tamanho or int(tamanho.get('estoque', 0)) < reserva['quantidade']:
            return f"Estoque insuficiente para {reserva['produto'].nome} ({reserva['cor']}, {reserva['tamanho']}). Atualize a sacola para continuar."

    for reserva in reservas.values():
        atualizar_estoque_variante(
            reserva['produto'],
            reserva['cor'],
            reserva['tamanho'],
            -reserva['quantidade'],
            origem=origem,
            motivo='Reativação do pedido abandonado',
            pedido_id=pedido.id,
            usuario_id=pedido.usuario_id,
        )
    pedido.status = 'ABERTO'
    pedido.criado_em = datetime.utcnow()
    pedido.ultima_atividade_cliente_em = datetime.utcnow()
    pedido.data_atualizacao = datetime.utcnow()
    return None

@main_bp.route('/api/pedidos/<int:pedido_id>/recuperar', methods=['POST'])
@login_required
def api_recuperar_pedido(pedido_id):
    expirar_pedidos_nao_pagos(pedido_id=pedido_id)
    pedido_original = db.session.get(Pedido, pedido_id)
    if not pedido_original or pedido_original.usuario_id != current_user.id:
        return jsonify({"sucesso": False, "mensagem": "Pedido não encontrado."}), 404

    try:
        itens_originais = json.loads(pedido_original.itens or '[]')
    except (TypeError, json.JSONDecodeError):
        return jsonify({"sucesso": False, "mensagem": "Os itens deste pedido não podem ser recuperados."}), 409
    if not isinstance(itens_originais, list) or not itens_originais:
        return jsonify({"sucesso": False, "mensagem": "Este pedido não possui itens para recuperar."}), 409

    reservas = {}
    itens_recuperados = []
    try:
        for item in itens_originais:
            if not isinstance(item, dict):
                raise ValueError("Há um item inválido no histórico deste pedido.")
            try:
                produto_id = int(item.get('id'))
                quantidade = int(item.get('quantidade') or 0)
            except (TypeError, ValueError) as erro:
                raise ValueError("Há um produto ou quantidade inválida no pedido.") from erro
            if quantidade <= 0:
                raise ValueError("Há uma quantidade inválida no pedido.")

            produto = db.session.get(Produto, produto_id)
            if not produto:
                raise ValueError(f"O produto '{item.get('nome', 'selecionado')}' não está mais cadastrado.")
            if not produto.ativo:
                raise ValueError(f"O produto '{produto.nome}' está inativo e não pode ser recuperado.")

            cor = str(item.get('cor') or '').strip()
            tamanho_nome = str(item.get('tamanho') or '').strip()
            variante = next((
                variante for variante in variantes_do_produto(produto)
                if chave_cor(variante.get('cor')) == chave_cor(cor)
            ), None)
            tamanho = next((
                tamanho for tamanho in (variante or {}).get('tamanhos', [])
                if str(tamanho.get('nome') or '').strip().casefold() == tamanho_nome.casefold()
            ), None)
            if not tamanho:
                raise ValueError(
                    f"A variação {produto.nome} ({cor or 'Cor não definida'}, "
                    f"{tamanho_nome or 'tamanho não definido'}) não está mais disponível."
                )
            preco_unitario = float(tamanho.get('preco') or 0)
            if preco_unitario <= 0:
                raise ValueError(f"O produto '{produto.nome}' está sem preço atual.")

            chave = (produto.id, chave_cor(cor), tamanho_nome.casefold())
            reserva = reservas.setdefault(chave, {
                'produto': produto,
                'cor': cor,
                'tamanho': str(tamanho.get('nome') or tamanho_nome),
                'quantidade': 0,
            })
            reserva['quantidade'] += quantidade
            item_recuperado = next((
                existente for existente in itens_recuperados
                if existente.get('id') == produto.id
                and chave_cor(existente.get('cor')) == chave_cor(cor)
                and str(existente.get('tamanho') or '').casefold() == tamanho_nome.casefold()
            ), None)
            if item_recuperado:
                item_recuperado['quantidade'] = int(item_recuperado['quantidade'] or 0) + quantidade
            else:
                itens_recuperados.append({
                    **item,
                    'id': produto.id,
                    'nome': produto.nome,
                    'referencia': produto.codigo or '-',
                    'cor': cor,
                    'tamanho': reserva['tamanho'],
                    **precos_para_venda(produto, preco_unitario),
                    'quantidade': quantidade,
                })
    except ValueError as erro:
        db.session.rollback()
        return jsonify({"sucesso": False, "mensagem": str(erro)}), 409

    for reserva in reservas.values():
        variante = next((
            variante for variante in variantes_do_produto(reserva['produto'])
            if chave_cor(variante.get('cor')) == chave_cor(reserva['cor'])
        ), None)
        tamanho = next((
            tamanho for tamanho in (variante or {}).get('tamanhos', [])
            if str(tamanho.get('nome') or '').strip().casefold() == str(reserva['tamanho']).casefold()
        ), None)
        estoque_disponivel = int((tamanho or {}).get('estoque') or 0)
        if estoque_disponivel < reserva['quantidade']:
            db.session.rollback()
            return jsonify({
                "sucesso": False,
                "mensagem": (
                    f"Estoque insuficiente para {reserva['produto'].nome} "
                    f"({reserva['cor'] or 'Cor não definida'}, {reserva['tamanho']}). "
                    f"Restam {estoque_disponivel} unidades no momento."
                ),
                "item_indisponivel": {
                    "id": reserva['produto'].id,
                    "nome": reserva['produto'].nome,
                    "cor": reserva['cor'],
                    "tamanho": reserva['tamanho'],
                },
            }), 409

    pode_reutilizar = (
        pedido_original.status in {'ABERTO', 'PAGAMENTO'}
        and not pedido_prazo_pagamento_expirado(pedido_original)
    )
    if pode_reutilizar:
        novo_pedido = pedido_original
        novo_pedido.status = 'ABERTO'
    else:
        novo_pedido = Pedido(
            usuario_id=current_user.id,
            status='ABERTO',
            forma_pagamento='MERCADO_PAGO',
            frete_tipo=pedido_original.frete_tipo or 'Não selecionado',
            frete_estimado=pedido_original.frete_estimado or 0,
            observacao=pedido_original.observacao,
            endereco=pedido_original.endereco,
        )
        db.session.add(novo_pedido)
        db.session.flush()

    try:
        if novo_pedido is not pedido_original:
            for reserva in reservas.values():
                resultado = atualizar_estoque_variante(
                    reserva['produto'],
                    reserva['cor'],
                    reserva['tamanho'],
                    -reserva['quantidade'],
                    origem='PEDIDO',
                    motivo='Recuperação de pedido do histórico',
                    pedido_id=novo_pedido.id,
                    usuario_id=current_user.id,
                )
                if resultado is None:
                    raise ValueError("Não foi possível reservar a variação recuperada.")
        novo_pedido.itens = json.dumps(itens_recuperados, ensure_ascii=False)
        recalcular_total_pedido(novo_pedido)
        novo_pedido.criado_em = datetime.utcnow()
        novo_pedido.data_atualizacao = datetime.utcnow()
        db.session.commit()
    except (TypeError, ValueError, json.JSONDecodeError) as erro:
        db.session.rollback()
        return jsonify({"sucesso": False, "mensagem": str(erro)}), 409
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Falha ao recuperar o pedido %s.', pedido_original.id)
        return jsonify({"sucesso": False, "mensagem": "Não foi possível recuperar o pedido."}), 500

    return jsonify({
        "sucesso": True,
        "pedido_id": novo_pedido.id,
        "mensagem": "Pedido recuperado e itens colocados no carrinho.",
        "carrinho": itens_recuperados,
    })


@main_bp.route('/api/pedidos/<int:pedido_id>/pix/renovar', methods=['POST'])
@login_required
def api_renovar_pix_expirado(pedido_id):
    expirar_pedidos_nao_pagos(pedido_id=pedido_id)
    pedido = db.session.get(Pedido, pedido_id)
    if not pedido or pedido.usuario_id != current_user.id:
        return jsonify({"sucesso": False, "mensagem": "Pedido não encontrado."}), 404
    if pedido.status in STATUS_PEDIDOS_PAGOS:
        return jsonify({
            "sucesso": False,
            "mensagem": "Este pedido já foi pago. Não é necessário gerar outro Pix.",
            "pagamento_confirmado": True,
        }), 409
    if (
        pedido.status != 'EXPIRADO'
        or pedido.forma_pagamento != 'MERCADO_PAGO'
        or pedido.pix_ativo
    ):
        return jsonify({
            "sucesso": False,
            "mensagem": "Este Pix ainda não expirou ou não pode ser renovado.",
        }), 409
    return api_recuperar_pedido(pedido_id)

def ler_precos_formulario(form, prefixo=''):
    precos = {}
    for tamanho in ('p', 'm', 'g', 'gg'):
        valor = form.get(f'{prefixo}preco_{tamanho}')
        precos[tamanho] = float(valor) if valor not in (None, '') else None
    return precos

# ==========================================
# ROTAS DA LOJA E AUTENTICAÇÃO
# ==========================================
@main_bp.route('/health')
def health():
    return jsonify({"status": "ok"})


def categorias_aceitas_vitrine(categoria):
    return {
        'conjuntos': {'conjunto-calca-top-estampado', 'conjunto-calca-top-liso', 'short-top', 'short-saia'},
        'leggings': {'calca'},
        'casacos': {'blusas-casacos'},
        'tops': {'top'},
    }.get(categoria, {categoria})


def filtro_produtos_em_promocao():
    return or_(
        Produto.promocao.is_(True),
        and_(
            Produto.desconto_tipo.in_({'percentual', 'valor'}),
            Produto.desconto_valor > 0,
        ),
    )


def consulta_catalogo(categoria=None, promocoes=None):
    consulta = Produto.query.filter(Produto.ativo.is_(True))
    if promocoes is True:
        consulta = consulta.filter(filtro_produtos_em_promocao())
    elif promocoes is False:
        consulta = consulta.filter(and_(
            or_(Produto.promocao.is_(False), Produto.promocao.is_(None)),
            or_(
                Produto.desconto_tipo.is_(None),
                ~Produto.desconto_tipo.in_({'percentual', 'valor'}),
                Produto.desconto_valor.is_(None),
                Produto.desconto_valor <= 0,
            ),
        ))

    if categoria:
        categorias_aceitas = categorias_aceitas_vitrine(categoria)
        categorias_conhecidas = tuple(CATEGORIAS_PRODUTO)
        consulta = consulta.filter(or_(
            Produto.categoria.in_(categorias_aceitas),
            Produto.categoria.is_(None),
            ~Produto.categoria.in_(categorias_conhecidas),
        ))
    return consulta.order_by(Produto.promocao.desc(), Produto.nome.asc(), Produto.id.asc())


def carregar_produtos_vitrine(ids):
    if not ids:
        return []
    produtos = Produto.query.options(
        selectinload(Produto.imagens),
    ).filter(Produto.id.in_(ids)).all()
    por_id = {produto.id: produto for produto in produtos}
    return [por_id[produto_id] for produto_id in ids if produto_id in por_id]


def paginar_catalogo(consulta, pagina, categoria=None, por_pagina=ITENS_POR_PAGINA_VITRINE):
    pagina = max(1, pagina)
    if not categoria:
        paginacao = consulta.options(
            selectinload(Produto.imagens),
        ).paginate(page=pagina, per_page=por_pagina, error_out=False)
        if paginacao.pages and pagina > paginacao.pages:
            return consulta.options(
                selectinload(Produto.imagens),
            ).paginate(page=paginacao.pages, per_page=por_pagina, error_out=False)
        return paginacao

    categorias_aceitas = categorias_aceitas_vitrine(categoria)
    produtos_filtrados = [
        produto for produto in consulta.all()
        if categoria_para_exibicao(produto) in categorias_aceitas
    ]
    total_paginas = max(1, (len(produtos_filtrados) + por_pagina - 1) // por_pagina)
    pagina = min(pagina, total_paginas)
    inicio = (pagina - 1) * por_pagina
    produtos_pagina = carregar_produtos_vitrine(
        [produto.id for produto in produtos_filtrados[inicio:inicio + por_pagina]],
    )
    return type('PaginaProdutos', (), {
        'items': produtos_pagina,
        'page': pagina,
        'has_prev': pagina > 1,
        'has_next': pagina < total_paginas,
        'prev_num': pagina - 1,
        'next_num': pagina + 1,
        'iter_pages': lambda *args, **kwargs: range(1, total_paginas + 1),
    })()


def produtos_destaque_vitrine(categoria=None):
    consulta = consulta_catalogo(categoria, promocoes=True)
    if categoria:
        categorias_aceitas = categorias_aceitas_vitrine(categoria)
        produtos = [
            produto for produto in consulta.all()
            if categoria_para_exibicao(produto) in categorias_aceitas
        ][:LIMITE_DESTAQUES_PROMOCAO]
        return carregar_produtos_vitrine([produto.id for produto in produtos])
    ids = [
        produto.id for produto in consulta.limit(LIMITE_DESTAQUES_PROMOCAO).all()
    ]
    return carregar_produtos_vitrine(ids)


@main_bp.route('/')
def index():
    limpar_carrinhos_abandonados()
    expirar_pedidos_nao_pagos()
    
    nova_visita = Visita(ip=request.remote_addr)
    db.session.add(nova_visita)
    db.session.commit()
    
    email_admin = current_app.config.get('ADMIN_EMAIL')
    senha_admin = current_app.config.get('ADMIN_PASSWORD')
    if Admin.query.first() is None and email_admin and senha_admin:
        hashed_admin = generate_password_hash(senha_admin, method='pbkdf2:sha256')
        db.session.add(Admin(email=email_admin, senha=hashed_admin))
        db.session.commit()

    imagens_site = garantir_imagens_site()
    imagens_hero = [
        imagem_hero_otimizada(imagens_site[chave])
        for chave in ('banner_hero', 'banner_hero_2', 'banner_hero_3')
        if imagem_disponivel(imagens_site.get(chave))
    ]

    categoria = request.args.get('categoria', '').strip().casefold()
    ver_todas_promocoes = request.args.get('promocoes') == '1'
    consulta_produtos = consulta_catalogo(
        categoria,
        promocoes=True if ver_todas_promocoes else False,
    )
    produtos_paginados = paginar_catalogo(
        consulta_produtos,
        request.args.get('page', 1, type=int),
        categoria=categoria,
    )
    produtos_destaque = [] if ver_todas_promocoes else produtos_destaque_vitrine(categoria)

    return render_template('index.html', 
                           produtos=produtos_paginados,
                           produtos_destaque=produtos_destaque,
                           ver_todas_promocoes=ver_todas_promocoes,
                           imagens_site=imagens_site,
                           imagens_hero=imagens_hero,
                           whatsapp_loja_url=link_whatsapp_cliente(current_app.config.get('WHATSAPP_LOJA')),
                           usuario_logado=current_user.is_authenticated,
                           nome_usuario=current_user.nome if current_user.is_authenticated else '',
                           nome_cliente_atual=(
                               current_user.nome if current_user.is_authenticated
                               else session.get(CHAVE_NOME_CARRINHO_VISITANTE, '')
                           ),
                           whatsapp_cliente_atual=(
                               current_user.whatsapp if current_user.is_authenticated
                               else session.get(CHAVE_WHATSAPP_CARRINHO_VISITANTE, '')
                           ),
                           pedido_sem_minimo=current_user.is_authenticated and current_user.pedido_sem_minimo,
                           compras_ativas=compras_ativas(),
                           google_login_enabled=current_app.config.get('GOOGLE_LOGIN_ENABLED', False),
                           categoria_atual=categoria,
                           categoria_nome=CATEGORIAS_PRODUTO.get(
                               categoria,
                               categoria.replace('-', ' ').title()
                           ))

@main_bp.route('/api/produtos/buscar')
def api_buscar_produtos():
    termo = re.sub(r'\s+', ' ', str(request.args.get('q') or '').strip())
    if len(termo) < 2:
        return jsonify([])

    produtos = Produto.query.filter(
        Produto.ativo.is_(True),
        or_(Produto.nome.ilike(f'%{termo}%'), Produto.codigo.ilike(f'%{termo}%'))
    ).order_by(Produto.promocao.desc(), Produto.nome.asc()).all()
    return jsonify([
        {
            'id': produto.id,
            'codigo': produto.codigo or '-',
            'nome': produto.nome,
            'preco_minimo': produto.preco_minimo,
            'preco_minimo_original': produto.preco_minimo_original,
            'desconto_ativo': produto.desconto_ativo,
            'desconto_tipo': produto.desconto_tipo if produto.desconto_ativo else None,
            'desconto_valor': produto.desconto_valor if produto.desconto_ativo else None,
            'imagem_url': url_for('static', filename=produto.imagem_url) if imagem_disponivel(produto.imagem_url) else '',
            'variantes': variantes_com_cor_hex(variantes_para_venda(produto)),
        }
        for produto in produtos
    ])


@main_bp.route('/api/vitrine/produtos')
def api_vitrine_produtos():
    categoria = request.args.get('categoria', '').strip().casefold()
    ver_todas_promocoes = request.args.get('promocoes') == '1'
    produtos = paginar_catalogo(
        consulta_catalogo(
            categoria,
            promocoes=True if ver_todas_promocoes else False,
        ),
        request.args.get('page', 1, type=int),
        categoria=categoria,
    )
    return jsonify({
        'html': render_template(
            'partials/product_cards.html',
            produtos=produtos.items,
            compras_ativas=compras_ativas(),
        ),
        'pagination_html': render_template(
            'partials/product_pagination.html',
            produtos=produtos,
            categoria_atual=categoria,
            ver_todas_promocoes=ver_todas_promocoes,
        ),
        'empty_message': (
            'Não há produtos em promoção no momento.'
            if ver_todas_promocoes
            else 'Não há produtos nesta categoria.'
        ),
        'has_next': produtos.has_next,
        'next_page': produtos.next_num if produtos.has_next else None,
    })


@main_bp.route('/api/cadastro', methods=['POST'])
def api_cadastro():
    dados = request.get_json(silent=True) or {}
    nome = re.sub(r'\s+', ' ', str(dados.get('nome') or '').strip())
    whatsapp = str(dados.get('whatsapp') or '').strip()
    whatsapp_normalizado = re.sub(r'\D', '', whatsapp)
    if not nome or not whatsapp_normalizado:
        return jsonify({"sucesso": False, "mensagem": "Informe seu nome e WhatsApp."}), 400
    if len(whatsapp_normalizado) < 10 or len(whatsapp_normalizado) > 15:
        return jsonify({"sucesso": False, "mensagem": "Informe um número de WhatsApp válido."}), 400
    if any(re.sub(r'\D', '', usuario.whatsapp or '') == whatsapp_normalizado for usuario in Usuario.query.all()):
        return jsonify({"sucesso": False, "mensagem": "Este WhatsApp já está cadastrado. Faça login."})

    novo_usuario = Usuario(
        nome=nome,
        email=f'whatsapp+{whatsapp_normalizado}@clientes.leyly.local',
        senha=generate_password_hash(secrets.token_urlsafe(32), method='pbkdf2:sha256'),
        whatsapp=whatsapp_normalizado,
    )
    db.session.add(novo_usuario)
    db.session.commit()
    login_user(novo_usuario)
    identificar_carrinho_visitante(novo_usuario)
    db.session.commit()
    return jsonify({"sucesso": True, "mensagem": "Cadastro realizado com sucesso!"})

@main_bp.route('/api/login', methods=['POST'])
def api_login():
    dados = request.get_json(silent=True) or {}
    nome_informado = re.sub(r'\s+', ' ', str(dados.get('nome') or '').strip())
    nome = nome_informado.casefold()
    whatsapp = re.sub(r'\D', '', str(dados.get('whatsapp') or ''))
    if not nome or len(nome_informado) > 100:
        return jsonify({"sucesso": False, "mensagem": "Informe seu nome (até 100 caracteres)."}), 400
    if len(whatsapp) < 10 or len(whatsapp) > 15:
        return jsonify({"sucesso": False, "mensagem": "Informe um número de WhatsApp válido."}), 400

    usuario = next((
        item for item in Usuario.query.all()
        if re.sub(r'\s+', ' ', item.nome.strip()).casefold() == nome
        and re.sub(r'\D', '', item.whatsapp or '') == whatsapp
    ), None)
    if not usuario:
        usuario = Usuario(
            nome=nome_informado,
            email=f'visitante+{secrets.token_urlsafe(24)}@clientes.leyly.local',
            senha=generate_password_hash(secrets.token_urlsafe(32), method='pbkdf2:sha256'),
            whatsapp=whatsapp,
        )
        db.session.add(usuario)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            current_app.logger.exception('Falha ao criar perfil temporário para checkout.')
            return jsonify({
                "sucesso": False,
                "mensagem": "Não foi possível iniciar seu pedido agora. Tente novamente.",
            }), 500

    login_user(usuario)
    identificar_carrinho_visitante(usuario)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Falha ao associar o carrinho ao cliente %s.', usuario.id)
        return jsonify({
            "sucesso": False,
            "mensagem": "Não foi possível salvar seus dados no pedido. Tente novamente.",
        }), 500
    return jsonify({"sucesso": True, "nome": usuario.nome})

@main_bp.route('/api/onesignal/subscription', methods=['POST'])
@login_required
def salvar_assinatura_onesignal():
    dados = request.get_json(silent=True) or {}
    subscription_id = dados.get('subscription_id')
    if not isinstance(subscription_id, str) or not subscription_id.strip() or len(subscription_id.strip()) > 255:
        return jsonify({"sucesso": False, "mensagem": "Informe um identificador de assinatura válido."}), 400

    current_user.onesignal_subscription_id = subscription_id.strip()
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Falha ao salvar a assinatura OneSignal do usuário %s.', current_user.id)
        return jsonify({"sucesso": False, "mensagem": "Não foi possível salvar a assinatura de notificações."}), 500
    return jsonify({"sucesso": True})

@main_bp.route('/OneSignalSDKWorker.js')
def onesignal_service_worker():
    if not current_app.config.get('ONESIGNAL_APP_ID'):
        abort(404)
    return current_app.send_static_file('OneSignalSDKWorker.js')

def enviar_notificacao_carrinho(usuario, pedido):
    app_id = str(current_app.config.get('ONESIGNAL_APP_ID') or '').strip()
    rest_api_key = str(current_app.config.get('ONESIGNAL_REST_API_KEY') or '').strip()
    subscription_id = str(usuario.onesignal_subscription_id or '').strip()
    if not app_id or not rest_api_key:
        raise RuntimeError('Configure ONESIGNAL_APP_ID e ONESIGNAL_REST_API_KEY para enviar notificações.')
    if not subscription_id:
        raise ValueError('O cliente ainda não autorizou notificações neste dispositivo.')

    if has_request_context():
        link_carrinho = url_for(
            'main.index',
            abrir_carrinho='1',
            _anchor='cartDrawer',
            _external=True,
        )
    else:
        public_store_url = current_app.config.get('PUBLIC_STORE_URL')
        if not public_store_url:
            raise RuntimeError('Configure PUBLIC_STORE_URL para enviar push fora de uma requisição web.')
        link_carrinho = f'{public_store_url}/?abrir_carrinho=1#cartDrawer'
    resposta = requests.post(
        'https://api.onesignal.com/notifications',
        headers={
            'Authorization': f'Key {rest_api_key}',
            'Content-Type': 'application/json',
        },
        json={
            'app_id': app_id,
            'include_subscription_ids': [subscription_id],
            'headings': {'pt': 'Sua sacola continua salva'},
            'contents': {
                'pt': f'Olá {usuario.nome}, suas peças ainda estão esperando por você.'
            },
            'url': link_carrinho,
            'data': {'pedido_id': pedido.id},
        },
        timeout=10,
    )
    try:
        resposta.raise_for_status()
    except requests.RequestException:
        current_app.logger.exception('Falha ao enviar notificação OneSignal do pedido %s.', pedido.id)
        raise
    resultado = resposta.json()
    if resultado.get('errors'):
        raise RuntimeError(f"OneSignal recusou a notificação: {resultado['errors']}")
    return resultado

@main_bp.route('/login/google')
def login_google():
    google = current_app.extensions.get('google_oauth')
    if not google:
        flash('O acesso com Google ainda não foi configurado.')
        return redirect(url_for('main.index'))
    if current_app.config.get('IS_RENDER'):
        redirect_uri = url_for('main.login_google_callback', _external=True, _scheme='https')
    else:
        redirect_uri = url_for('main.login_google_callback', _external=True)
    return google.authorize_redirect(redirect_uri)

@main_bp.route('/login/google/callback')
def login_google_callback():
    google = current_app.extensions.get('google_oauth')
    if not google:
        flash('O acesso com Google ainda não foi configurado.')
        return redirect(url_for('main.index'))

    try:
        token = google.authorize_access_token()
        userinfo = token.get('userinfo') or google.userinfo()
        google_sub = str(userinfo.get('sub') or '').strip()
        email = str(userinfo.get('email') or '').strip().lower()
        if not google_sub or not email or userinfo.get('email_verified') is not True:
            flash('O Google não confirmou um e-mail válido para esta conta.')
            return redirect(url_for('main.index'))

        usuario = Usuario.query.filter_by(google_sub=google_sub).first()
        if not usuario:
            usuario = db.session.query(Usuario).filter(db.func.lower(Usuario.email) == email).first()
            if usuario and usuario.google_sub and usuario.google_sub != google_sub:
                flash('Este e-mail já está vinculado a outra conta Google.')
                return redirect(url_for('main.index'))
            if usuario:
                usuario.google_sub = google_sub
            else:
                usuario = Usuario(
                    nome=str(userinfo.get('name') or email.split('@')[0]).strip(),
                    email=email,
                    senha=generate_password_hash(secrets.token_urlsafe(48), method='pbkdf2:sha256'),
                    google_sub=google_sub,
                )
                db.session.add(usuario)
        db.session.commit()
        login_user(usuario)
        identificar_carrinho_visitante(usuario)
        db.session.commit()
        return redirect(url_for('main.index'))
    except IntegrityError:
        db.session.rollback()
        usuario = Usuario.query.filter_by(google_sub=google_sub).first() if 'google_sub' in locals() else None
        if usuario:
            login_user(usuario)
            identificar_carrinho_visitante(usuario)
            db.session.commit()
            return redirect(url_for('main.index'))
        flash('Não foi possível vincular esta conta Google. Tente novamente.')
        return redirect(url_for('main.index'))
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Falha no login Google.')
        flash('Não foi possível entrar com Google. Tente novamente.')
        return redirect(url_for('main.index'))

@main_bp.route('/logout')
def logout():
    logout_user()
    return redirect(url_for('main.index'))

# ==========================================
# ROTAS DO PAINEL ADMIN
# ==========================================
@main_bp.route('/admin/login', methods=['GET', 'POST'])
def admin_login():
    if session.get('admin_logado'):
        return redirect(url_for('main.admin_dashboard', pagina='pedidos' if tipo_acesso_admin_atual() == 'vendedora' else None))

    if Admin.query.count() == 0 and current_app.config.get('ADMIN_EMAIL') and current_app.config.get('ADMIN_PASSWORD'):
        db.session.add(Admin(
            email=current_app.config['ADMIN_EMAIL'],
            senha=generate_password_hash(current_app.config['ADMIN_PASSWORD'], method='pbkdf2:sha256')
        ))
        db.session.commit()

    erro = None
    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        admin = Admin.query.filter(db.func.lower(Admin.email) == email).first()
        if admin and check_password_hash(admin.senha, request.form.get('senha')):
            session['admin_logado'] = True
            session['admin_id'] = admin.id
            return redirect(url_for(
                'main.admin_dashboard',
                pagina='pedidos' if admin.tipo_acesso == 'vendedora' else None,
            ))
        erro = "Credenciais administrativas inválidas."
    return render_template('admin_login.html', erro=erro)

@main_bp.route('/admin/logout')
def admin_logout():
    session.pop('admin_logado', None)
    return redirect(url_for('main.admin_login'))

@main_bp.route('/admin')
@role_required('admin', 'vendedora')
def admin_dashboard():
    tipo_acesso = tipo_acesso_admin_atual()
    if tipo_acesso == 'vendedora' and request.args.get('pagina') != 'pedidos':
        return redirect(url_for('main.admin_dashboard', pagina='pedidos'))
    return render_template(
        'admin.html',
        categorias_produto=CATEGORIAS_PRODUTO,
        compras_ativas=compras_ativas(),
        tipo_acesso_admin=tipo_acesso,
        pagina_inicial='pedidos' if tipo_acesso == 'vendedora' else 'dashboard',
    )

@main_bp.route('/admin/pedidos/imprimir-lote')
@role_required('admin', 'vendedora')
def admin_imprimir_pedidos_em_lote():
    ids_raw = request.args.get('ids', '')
    partes_ids = [parte.strip() for parte in ids_raw.split(',')]
    if not ids_raw.strip() or any(not parte.isdigit() for parte in partes_ids):
        abort(400)
    try:
        ids = list(dict.fromkeys(int(parte) for parte in partes_ids))
    except ValueError:
        abort(400)

    pedidos_encontrados = Pedido.query.options(joinedload(Pedido.usuario)).filter(Pedido.id.in_(ids)).all()
    pedidos_por_id = {pedido.id: pedido for pedido in pedidos_encontrados}
    if len(pedidos_por_id) != len(ids):
        abort(404)

    pedidos = [pedidos_por_id[pedido_id] for pedido_id in ids]
    itens_por_pedido = {}
    ids_produtos = set()
    for pedido in pedidos:
        itens = json.loads(pedido.itens or '[]')
        itens_por_pedido[pedido.id] = itens
        for item in itens:
            id_produto = item.get('id')
            if isinstance(id_produto, (int, str)) and str(id_produto).isdigit():
                ids_produtos.add(int(id_produto))

    produtos = (
        Produto.query.options(selectinload(Produto.imagens)).filter(Produto.id.in_(ids_produtos)).all()
        if ids_produtos else []
    )
    produtos_por_id = {produto.id: produto for produto in produtos}
    for pedido in pedidos:
        pedido.itens_para_pdf = itens_por_pedido[pedido.id]
        pedido.subtotal_pedido, pedido.total_pedido = recalcular_total_pedido(pedido)
        pedido.taxa_excursao = taxa_excursao_centavos(pedido.frete_tipo) / 100
        for item in pedido.itens_para_pdf:
            id_produto = item.get('id')
            produto = produtos_por_id.get(int(id_produto)) if str(id_produto).isdigit() else None
            item['codigo'] = produto.codigo if produto else item.get('codigo') or item.get('referencia') or '-'
            imagem_produto = (
                produto.imagem_url or (produto.imagens[0].imagem_url if produto.imagens else '')
            ) if produto else ''
            if imagem_produto:
                base_imagem, extensao_imagem = os.path.splitext(imagem_produto)
                imagem_preview = imagem_produto if extensao_imagem.lower() == '.gif' else f'{base_imagem}.thumb.webp'
                if not imagem_disponivel(imagem_preview):
                    imagem_preview = imagem_produto
                item['imagem_url'] = (
                    url_for('static', filename=imagem_preview) if imagem_disponivel(imagem_preview) else ''
                )
            else:
                item['imagem_url'] = ''

    return render_template('imprimir_lote.html', pedidos=pedidos)

@main_bp.route('/admin/pedidos/lote/marcar-impresso', methods=['POST'])
@role_required('admin', 'vendedora')
def admin_marcar_pedidos_impressos_em_lote():
    dados = request.get_json(silent=True) or {}
    ids_recebidos = dados.get('ids') if isinstance(dados, dict) else None
    resposta, status_code = _marcar_pedidos_separacao_em_lote(ids_recebidos)
    if status_code != 200:
        return jsonify(resposta), status_code
    return jsonify({"success": True})

@main_bp.route('/admin/carrinhos-abandonados')
@role_required('admin', 'vendedora')
def admin_carrinhos_abandonados():
    return render_template(
        'admin.html',
        categorias_produto=CATEGORIAS_PRODUTO,
        compras_ativas=compras_ativas(),
        tipo_acesso_admin=tipo_acesso_admin_atual(),
        pagina_inicial='carrinhos-abandonados',
    )

@main_bp.route('/api/admin/compras', methods=['POST'])
def api_admin_compras():
    if not session.get('admin_logado'):
        return jsonify({"sucesso": False, "mensagem": "Não autorizado."}), 403

    ativo = (request.get_json(silent=True) or {}).get('ativas')
    if not isinstance(ativo, bool):
        return jsonify({"sucesso": False, "mensagem": "Informe se as compras devem ficar ativas."}), 400

    configuracao = db.session.get(ConfiguracaoLoja, 'compras_ativas')
    if configuracao is None:
        configuracao = ConfiguracaoLoja(chave='compras_ativas', valor=ativo)
        db.session.add(configuracao)
    else:
        configuracao.valor = ativo
    db.session.commit()
    return jsonify({"sucesso": True, "ativas": configuracao.valor})

@main_bp.route('/api/admin/admins', methods=['GET', 'POST'])
def api_admin_admins():
    if not session.get('admin_logado'):
        return jsonify({"sucesso": False, "mensagem": "Não autorizado."}), 403

    if request.method == 'GET':
        administradores = Admin.query.order_by(Admin.email.asc()).all()
        return jsonify([
            {"id": admin.id, "email": admin.email, "tipo_acesso": admin.tipo_acesso}
            for admin in administradores
        ])

    dados = request.get_json(silent=True) or {}
    email = str(dados.get('email', '')).strip().lower()
    senha = str(dados.get('senha', ''))
    tipo_acesso = str(dados.get('tipo_acesso') or 'admin').strip().lower()
    if not email or '@' not in email:
        return jsonify({"sucesso": False, "mensagem": "Informe um e-mail válido."}), 400
    if len(senha) < 12:
        return jsonify({"sucesso": False, "mensagem": "A senha precisa ter pelo menos 12 caracteres."}), 400
    if tipo_acesso not in PAPEIS_ADMIN:
        return jsonify({"sucesso": False, "mensagem": "Selecione um perfil de acesso válido."}), 400
    if db.session.query(Admin.id).filter(db.func.lower(Admin.email) == email).first():
        return jsonify({"sucesso": False, "mensagem": "Já existe um administrador com esse e-mail."}), 409

    novo_admin = Admin(
        email=email,
        senha=generate_password_hash(senha, method='pbkdf2:sha256'),
        tipo_acesso=tipo_acesso,
    )
    db.session.add(novo_admin)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        return jsonify({"sucesso": False, "mensagem": "Não foi possível criar o administrador."}), 500
    return jsonify({
        "sucesso": True,
        "id": novo_admin.id,
        "email": novo_admin.email,
        "tipo_acesso": novo_admin.tipo_acesso,
    }), 201

@main_bp.route('/api/admin/pedidos')
@role_required('admin', 'vendedora')
def api_admin_pedidos():
    inicio, fim_exclusivo, erro_periodo = limites_periodo_requisicao()
    if erro_periodo:
        return jsonify({"sucesso": False, "mensagem": erro_periodo}), 400
    busca = re.sub(r'\s+', ' ', str(
        request.args.get('busca') or request.args.get('q') or ''
    ).strip())
    busca_normalizada = busca.casefold()
    busca_sql = f'%{busca}%'
    telefone_busca = re.sub(r'\D', '', busca)
    limpar_carrinhos_abandonados()
    limpar_carrinhos_visitantes_expirados()

    chave_cache = ('pedidos', inicio, fim_exclusivo, busca_normalizada)
    dados_cache = None if busca else _get_admin_panel_cache(chave_cache)
    if dados_cache is not None:
        resposta = jsonify(dados_cache)
        resposta.headers['Cache-Control'] = 'private, no-store'
        return resposta

    consulta_pedidos = Pedido.query.options(
        load_only(
            Pedido.id,
            Pedido.usuario_id,
            Pedido.numero_separacao,
            Pedido.criado_em,
            Pedido.nome_cliente,
            Pedido.observacao,
            Pedido.endereco,
            Pedido.frete_tipo,
            Pedido.status,
            Pedido.forma_pagamento,
            Pedido.itens,
            Pedido.valor_total,
            Pedido.frete_estimado,
            Pedido.ultima_atividade_cliente_em,
            Pedido.data_atualizacao,
            Pedido.data_pagamento,
            Pedido.payment_id,
        ),
        joinedload(Pedido.usuario).load_only(Usuario.id, Usuario.nome, Usuario.whatsapp),
    )
    if busca:
        filtros_pedidos = [
            Pedido.nome_cliente.ilike(busca_sql),
            Pedido.id.cast(String).ilike(busca_sql),
            Usuario.nome.ilike(busca_sql),
            Usuario.whatsapp.ilike(busca_sql),
        ]
        codigo_visitante = re.search(r'(?:V[-\s]?)(\d+)', busca, re.IGNORECASE)
        if codigo_visitante:
            ids_pedidos_referencia = [
                carrinho.pedido_id
                for carrinho in CarrinhoVisitante.query.filter(
                    CarrinhoVisitante.id == int(codigo_visitante.group(1))
                ).all()
                if carrinho.pedido_id
            ]
            if ids_pedidos_referencia:
                filtros_pedidos.append(Pedido.id.in_(ids_pedidos_referencia))
        if telefone_busca:
            filtros_pedidos.append(
                db.func.replace(
                    db.func.replace(
                        db.func.replace(
                            db.func.replace(db.func.replace(Usuario.whatsapp, ' ', ''), '-', ''),
                            '(', '',
                        ),
                        ')', '',
                    ),
                    '+', '',
                ).ilike(f'%{telefone_busca}%')
            )
        consulta_pedidos = consulta_pedidos.outerjoin(Pedido.usuario).filter(or_(*filtros_pedidos))
    pedidos = consulta_pedidos.order_by(Pedido.id.asc()).all()
    ids_pedidos = [pedido.id for pedido in pedidos]
    referencias_visitantes = {}
    if ids_pedidos:
        referencias_visitantes = {
            carrinho_visitante.pedido_id: f'V-{carrinho_visitante.id:04d}'
            for carrinho_visitante in CarrinhoVisitante.query.filter(
                CarrinhoVisitante.pedido_id.in_(ids_pedidos)
            ).all()
        }
    numeros_pedidos_pagos = {
        pedido.id: numero
        for numero, pedido in enumerate(
            sorted(
                (pedido for pedido in pedidos if pedido.status in STATUS_PEDIDOS_PAGOS),
                key=lambda pedido: (data_referencia_pedido(pedido) or datetime.min, pedido.id),
            ),
            start=1,
        )
    }
    itens_por_pedido = {}
    ids_produtos = set()
    for pedido in pedidos:
        itens = [
            item_pedido_para_painel(item)
            for item in json.loads(pedido.itens or '[]')
        ]
        itens_por_pedido[pedido.id] = itens
        ids_produtos.update(
            int(item['id'])
            for item in itens
            if isinstance(item.get('id'), (int, str)) and str(item['id']).isdigit()
        )

    produtos = Produto.query.options(
        load_only(Produto.id, Produto.codigo, Produto.imagem_url),
    ).filter(Produto.id.in_(ids_produtos)).all() if ids_produtos else []
    produtos_por_id = {produto.id: produto for produto in produtos}
    ids_produtos_sem_imagem = [
        produto.id for produto in produtos if not produto.imagem_url
    ]
    imagens_produtos = {}
    if ids_produtos_sem_imagem:
        for produto_id, imagem_url in db.session.query(
            ProdutoImagem.produto_id,
            ProdutoImagem.imagem_url,
        ).filter(
            ProdutoImagem.produto_id.in_(ids_produtos_sem_imagem)
        ).order_by(ProdutoImagem.produto_id, ProdutoImagem.ordem).all():
            imagens_produtos.setdefault(produto_id, imagem_url)

    resultado = []
    agora_atividade = datetime.utcnow()
    totais_corrigidos = False
    for p in pedidos:
        valor_total_anterior = p.valor_total
        itens_pedido = itens_por_pedido[p.id]
        subtotal, total_pedido = recalcular_total_pedido(p, itens_pedido)
        p.valor_total = subtotal
        totais_corrigidos = totais_corrigidos or valor_total_anterior != subtotal
        taxa_excursao = taxa_excursao_centavos(p.frete_tipo) / 100
        if taxa_excursao and p.frete_estimado != taxa_excursao:
            p.frete_estimado = taxa_excursao
            totais_corrigidos = True
        itens_enriquecidos = []
        for item in itens_pedido:
            id_produto = item.get('id')
            prod = produtos_por_id.get(int(id_produto)) if str(id_produto).isdigit() else None
            item['codigo'] = prod.codigo if prod else item.get('codigo') or item.get('referencia') or '-'
            item['referencia'] = item['codigo']
            imagem_produto = (
                (prod.imagem_url or imagens_produtos.get(prod.id, ''))
                if prod else ''
            )
            if imagem_produto:
                base_imagem, extensao_imagem = os.path.splitext(imagem_produto)
                imagem_preview = imagem_produto if extensao_imagem.lower() == '.gif' else f'{base_imagem}.thumb.webp'
                if not imagem_disponivel(imagem_preview):
                    imagem_preview = imagem_produto
                item['imagem_url'] = (
                    url_for('static', filename=imagem_preview)
                    if imagem_disponivel(imagem_preview) else ''
                )
            else:
                item['imagem_url'] = ''
            itens_enriquecidos.append(item)

        if p.status == 'ABERTO' and not itens_enriquecidos:
            continue

        ultima_atividade = ultima_atividade_pedido(p)
        resultado.append({
            "id": p.id, "numero_separacao": numeros_pedidos_pagos.get(p.id), "referencia_visitante": referencias_visitantes.get(p.id), "cliente": p.nome_cliente or (p.usuario.nome if p.usuario else 'Cliente não identificado'), "whatsapp": p.usuario.whatsapp if p.usuario else None, "whatsapp_url": link_whatsapp_cliente(p.usuario.whatsapp if p.usuario else None), "nome_cliente": p.nome_cliente or (p.usuario.nome if p.usuario else 'Cliente não identificado'), "observacao": p.observacao or '', "endereco": p.endereco, "frete_tipo": p.frete_tipo,
            "status": p.status, "forma_pagamento": p.forma_pagamento, "total": subtotal,
            "payment_id": p.payment_id,
            "minutos_inativo": max(0, int((agora_atividade - ultima_atividade).total_seconds() // 60)),
            "total_pedido": total_pedido,
            "frete_estimado": p.frete_estimado or 0, "taxa_excursao": taxa_excursao, "itens": itens_enriquecidos, "aberto_em": utc_para_recife(p.criado_em).strftime('%d/%m/%Y %H:%M'), "atualizado": utc_para_recife(p.data_atualizacao).strftime('%d/%m %H:%M'), "no_periodo": data_dentro_periodo(data_referencia_pedido(p), inicio, fim_exclusivo)
        })

    consulta_carrinhos = CarrinhoVisitante.query
    if busca:
        filtros_carrinhos = [
            CarrinhoVisitante.nome_cliente.ilike(busca_sql),
            CarrinhoVisitante.whatsapp.ilike(busca_sql),
            CarrinhoVisitante.status.ilike(busca_sql),
            CarrinhoVisitante.id.cast(String).ilike(busca_sql),
            CarrinhoVisitante.pedido_id.cast(String).ilike(busca_sql),
        ]
        codigo_visitante = re.search(r'(?:V[-\s]?)(\d+)', busca, re.IGNORECASE)
        if codigo_visitante:
            filtros_carrinhos.append(CarrinhoVisitante.id == int(codigo_visitante.group(1)))
        if telefone_busca:
            filtros_carrinhos.append(
                db.func.replace(
                    db.func.replace(
                        db.func.replace(
                            db.func.replace(db.func.replace(CarrinhoVisitante.whatsapp, ' ', ''), '-', ''),
                            '(', '',
                        ),
                        ')', '',
                    ),
                    '+', '',
                ).ilike(f'%{telefone_busca}%')
            )
        consulta_carrinhos = consulta_carrinhos.filter(or_(*filtros_carrinhos))
    else:
        consulta_carrinhos = consulta_carrinhos.filter_by(status='ABERTO')
    carrinhos_visitantes = consulta_carrinhos.order_by(
        CarrinhoVisitante.data_atualizacao.asc(),
        CarrinhoVisitante.id.asc(),
    ).all()
    for carrinho_visitante in carrinhos_visitantes:
        try:
            itens_visitante = [
                item_pedido_para_painel(item)
                for item in json.loads(carrinho_visitante.itens or '[]')
            ]
        except (TypeError, json.JSONDecodeError):
            current_app.logger.exception(
                'Não foi possível carregar o carrinho visitante %s no painel.',
                carrinho_visitante.id,
            )
            continue
        if not itens_visitante:
            continue
        referencia = f'V-{carrinho_visitante.id:04d}'
        ultima_atividade = (
            carrinho_visitante.ultima_atividade_cliente_em
            or carrinho_visitante.data_atualizacao
            or carrinho_visitante.criado_em
        )
        subtotal = float(carrinho_visitante.valor_total or 0)
        total_pedido = subtotal
        resultado.append({
            'id': f'visitante-{carrinho_visitante.id}',
            'numero_pedido': referencia,
            'pedido_id': carrinho_visitante.pedido_id,
            'is_guest_cart': True,
            'nome_cliente': carrinho_visitante.nome_cliente,
            'cliente': carrinho_visitante.nome_cliente or f'Pedido #{referencia}',
            'whatsapp': carrinho_visitante.whatsapp,
            'whatsapp_formatado': formatar_whatsapp_cliente(carrinho_visitante.whatsapp),
            'whatsapp_url': link_whatsapp_cliente(carrinho_visitante.whatsapp),
            'observacao': '',
            'endereco': None,
            'frete_tipo': carrinho_visitante.frete_tipo,
            'frete_estimado': carrinho_visitante.frete_estimado or 0,
            'status': carrinho_visitante.status,
            'status_label': 'EM ANDAMENTO (COMPRANDO)' if carrinho_visitante.status == 'ABERTO' else carrinho_visitante.status,
            'forma_pagamento': None,
            'total': subtotal,
            'total_pedido': total_pedido,
            'minutos_inativo': max(0, int((agora_atividade - ultima_atividade).total_seconds() // 60)),
            'itens': itens_visitante,
            'aberto_em': utc_para_recife(carrinho_visitante.criado_em).strftime('%d/%m/%Y %H:%M'),
            'atualizado': utc_para_recife(carrinho_visitante.data_atualizacao).strftime('%d/%m %H:%M'),
            'no_periodo': True,
        })

    if totais_corrigidos:
        try:
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            current_app.logger.exception('Falha ao persistir totais recalculados dos pedidos no painel.')
            return jsonify({
                "sucesso": False,
                "mensagem": "Não foi possível atualizar os totais dos pedidos.",
            }), 500

    _set_admin_panel_cache(chave_cache, resultado)
    resposta = jsonify(resultado)
    resposta.headers['Cache-Control'] = 'private, no-store'
    return resposta


@main_bp.route('/api/admin/pedidos/<pedido_ref>')
@role_required('admin', 'vendedora')
def api_admin_detalhe_pedido(pedido_ref):
    pedido = None
    carrinho_visitante = None
    pedido_ref = str(pedido_ref or '').strip()

    if pedido_ref.startswith('visitante-'):
        carrinho_id_texto = pedido_ref.removeprefix('visitante-')
        if not carrinho_id_texto.isdigit():
            return jsonify({"sucesso": False, "mensagem": "Referência de carrinho inválida."}), 400
        carrinho_visitante = db.session.get(CarrinhoVisitante, int(carrinho_id_texto))
        if carrinho_visitante is None:
            return jsonify({"sucesso": False, "mensagem": "Carrinho não encontrado."}), 404
        if carrinho_visitante.pedido_id:
            pedido = db.session.get(Pedido, carrinho_visitante.pedido_id)
    elif pedido_ref.isdigit():
        pedido = Pedido.query.options(load_only(Pedido.id, Pedido.itens)).filter_by(
            id=int(pedido_ref),
        ).first()
    else:
        return jsonify({"sucesso": False, "mensagem": "Referência de pedido inválida."}), 400

    if pedido is None:
        if carrinho_visitante is not None:
            itens_json = carrinho_visitante.itens or '[]'
        else:
            return jsonify({"sucesso": False, "mensagem": "Pedido não encontrado."}), 404
    else:
        itens_json = pedido.itens or '[]'

    try:
        itens = json.loads(itens_json)
    except (TypeError, json.JSONDecodeError):
        current_app.logger.exception(
            'Não foi possível carregar os detalhes do pedido %s.',
            pedido_ref,
        )
        return jsonify({
            "sucesso": False,
            "mensagem": "Não foi possível carregar os itens deste pedido.",
        }), 500
    if not isinstance(itens, list) or any(not isinstance(item, dict) for item in itens):
        return jsonify({
            "sucesso": False,
            "mensagem": "Os itens deste pedido estão em formato inválido.",
        }), 409
    resposta = jsonify({
        "sucesso": True,
        "id": pedido.id if pedido is not None else carrinho_visitante.id,
        "pedido_id": pedido.id if pedido is not None else carrinho_visitante.pedido_id,
        "itens": itens,
    })
    resposta.headers['Cache-Control'] = 'private, no-store'
    return resposta


@main_bp.route('/admin/api/buscar-produtos')
@role_required('admin', 'vendedora')
def api_admin_buscar_produtos():
    termo = re.sub(r'\s+', ' ', str(request.args.get('q') or '').strip())
    if len(termo) < 2:
        return jsonify([])

    produtos = Produto.query.filter(
        Produto.ativo.is_(True),
        or_(Produto.nome.ilike(f'%{termo}%'), Produto.codigo.ilike(f'%{termo}%')),
    ).order_by(Produto.nome.asc()).limit(10).all()
    return jsonify([
        {
            'id': produto.id,
            'codigo': produto.codigo or '-',
            'nome': produto.nome,
            'imagem_url': produto.imagem_url or '',
            'variantes': variantes_com_cor_hex(variantes_para_venda(produto)),
        }
        for produto in produtos
    ])

@main_bp.route('/api/admin/carrinhos-abandonados')
@role_required('admin', 'vendedora')
def api_admin_carrinhos_abandonados():
    limpar_carrinhos_abandonados()
    agora = datetime.utcnow()
    limite = agora - timedelta(minutes=20)
    pedidos = Pedido.query.options(joinedload(Pedido.usuario)).filter(
        or_(
            and_(
                Pedido.status.in_(['ABERTO', 'PAGAMENTO', 'PENDENTE', 'CARRINHO ABERTO']),
                Pedido.payment_id.is_(None),
                db.func.coalesce(
                    Pedido.ultima_atividade_cliente_em,
                    Pedido.data_atualizacao,
                    Pedido.criado_em,
                ) <= limite,
            ),
            Pedido.status == 'ABANDONADO',
        ),
        Pedido.itens != '[]',
    ).order_by(Pedido.criado_em.asc(), Pedido.id.asc()).all()

    itens_por_pedido = {}
    ids_produtos = set()
    for pedido in pedidos:
        try:
            itens = json.loads(pedido.itens or '[]')
        except (TypeError, json.JSONDecodeError):
            current_app.logger.exception('Itens inválidos no carrinho abandonado do pedido %s.', pedido.id)
            return jsonify({"sucesso": False, "mensagem": "Não foi possível carregar os itens de um carrinho abandonado."}), 500
        if not isinstance(itens, list) or any(not isinstance(item, dict) for item in itens):
            current_app.logger.error('Formato inválido dos itens no carrinho abandonado do pedido %s.', pedido.id)
            return jsonify({"sucesso": False, "mensagem": "Não foi possível carregar os itens de um carrinho abandonado."}), 500
        itens_por_pedido[pedido.id] = itens
        ids_produtos.update(
            int(item['id']) for item in itens
            if str(item.get('id', '')).isdigit()
        )

    produtos_por_id = {
        produto.id: produto
        for produto in Produto.query.filter(Produto.id.in_(ids_produtos)).all()
    } if ids_produtos else {}
    resultado = []
    for pedido in pedidos:
        itens = itens_por_pedido[pedido.id]
        for item in itens:
            produto = produtos_por_id.get(int(item['id'])) if str(item.get('id', '')).isdigit() else None
            item['referencia'] = (
                produto.codigo if produto else item.get('referencia') or item.get('codigo') or '-'
            )

        _, total_pedido = recalcular_total_pedido(pedido)
        ultima_atividade = ultima_atividade_pedido(pedido)
        minutos_decorridos = max(0, int((agora - ultima_atividade).total_seconds() // 60))
        resultado.append({
            "id": pedido.id,
            "cliente": pedido.nome_cliente or (pedido.usuario.nome if pedido.usuario else 'Cliente não identificado'),
            "whatsapp": pedido.usuario.whatsapp if pedido.usuario else None,
            "whatsapp_url": link_whatsapp_cliente(pedido.usuario.whatsapp if pedido.usuario else None),
            "itens": itens,
            "status": pedido.status,
            "forma_pagamento": pedido.forma_pagamento,
            "total": total_pedido,
            "frete_tipo": pedido.frete_tipo or 'Não selecionado',
            "atualizado": utc_para_recife(pedido.data_atualizacao or datetime.utcnow()).strftime('%d/%m/%Y %H:%M'),
            "minutos_decorridos": minutos_decorridos,
            "lembrete_enviado": pedido.lembrete_enviado,
            "link_carrinho": url_for(
                'main.index',
                abrir_carrinho='1',
                _anchor='cartDrawer',
                _external=True,
            ),
        })
    return jsonify({"sucesso": True, "carrinhos": resultado})

@main_bp.route('/api/admin/carrinhos-abandonados/<int:pedido_id>/lembrete-enviado', methods=['POST'])
@role_required('admin', 'vendedora')
def api_admin_marcar_lembrete_carrinho_enviado(pedido_id):
    pedido = db.session.get(Pedido, pedido_id)
    if not pedido:
        return jsonify({"sucesso": False, "mensagem": "Carrinho não encontrado."}), 404
    if pedido.status not in {'ABERTO', 'PAGAMENTO', 'PENDENTE', 'CARRINHO ABERTO', 'ABANDONADO'}:
        return jsonify({"sucesso": False, "mensagem": "Este pedido não está mais aguardando recuperação."}), 409
    ultima_atividade = ultima_atividade_pedido(pedido)
    minutos_decorridos = max(
        0,
        int((datetime.utcnow() - ultima_atividade).total_seconds() // 60),
    )
    if minutos_decorridos < 30:
        return jsonify({"sucesso": False, "mensagem": "O lembrete só pode ser enviado após 30 minutos."}), 409
    if pedido.lembrete_enviado:
        return jsonify({"sucesso": True, "lembrete_enviado": True})

    pedido.lembrete_enviado = True
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Falha ao registrar o lembrete enviado para o pedido %s.', pedido_id)
        return jsonify({"sucesso": False, "mensagem": "Não foi possível registrar o lembrete enviado."}), 500
    return jsonify({"sucesso": True, "lembrete_enviado": True})

@main_bp.route('/api/admin/carrinhos-abandonados/<int:pedido_id>/recuperar', methods=['POST'])
@role_required('admin', 'vendedora')
def api_admin_recuperar_carrinho_abandonado(pedido_id):
    if not session.get('admin_logado'):
        return jsonify({"sucesso": False, "mensagem": "Não autorizado."}), 403

    pedido = db.session.get(Pedido, pedido_id)
    if not pedido:
        return jsonify({"sucesso": False, "mensagem": "Carrinho abandonado não encontrado."}), 404
    if pedido.status != 'ABANDONADO':
        return jsonify({"sucesso": False, "mensagem": "Este carrinho não está mais abandonado."}), 409
    if pedido.forma_pagamento == 'CARTAO_WHATSAPP':
        return jsonify({"sucesso": False, "mensagem": "Pedidos no cartão aguardam confirmação ou cancelamento administrativo."}), 409

    try:
        itens = json.loads(pedido.itens or '[]')
    except (TypeError, json.JSONDecodeError):
        return jsonify({"sucesso": False, "mensagem": "Não foi possível recuperar os itens salvos neste carrinho."}), 409
    if not isinstance(itens, list) or any(not isinstance(item, dict) for item in itens):
        return jsonify({"sucesso": False, "mensagem": "Os itens salvos neste carrinho estão inválidos."}), 409
    if not itens:
        return jsonify({"sucesso": False, "mensagem": "Este carrinho não possui itens para recuperar."}), 409

    erro_estoque = reativar_pedido_abandonado(pedido, itens, origem='AJUSTE_ADMIN')
    if erro_estoque:
        return jsonify({"sucesso": False, "mensagem": erro_estoque}), 409

    try:
        pedido.status = 'PAGAMENTO'
        pedido.payment_id = None
        pedido.pix_ativo = False
        pedido.pix_expira_em = None
        pedido.pix_expirado_em = None
        pedido.data_pagamento = None
        pedido.numero_separacao = None
        pedido.data_atualizacao = datetime.utcnow()
        pedido.ultima_atividade_cliente_em = pedido.data_atualizacao
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Falha ao recuperar o carrinho abandonado do pedido %s.', pedido_id)
        return jsonify({"sucesso": False, "mensagem": "Não foi possível recuperar o carrinho agora."}), 500
    return jsonify({"sucesso": True, "mensagem": "Pedido recuperado e enviado para aguardando pagamento."})

@main_bp.route('/api/admin/pedidos/atualizar-status', methods=['POST'])
@role_required('admin', 'vendedora')
def api_admin_atualizar_status_pedido():
    if not session.get('admin_logado'):
        return jsonify({"sucesso": False, "mensagem": "Não autorizado."}), 403
    dados = request.get_json(silent=True) or {}
    pedido = db.session.get(Pedido, dados.get('id'))
    status_novo = str(dados.get('status') or '').upper()
    status_validos = {'ABERTO', 'PAGAMENTO', 'PAGO', 'SEPARACAO', 'ENVIADO', 'CONCLUIDO', 'ABANDONADO'}
    if not pedido:
        return jsonify({"sucesso": False, "mensagem": "Pedido não encontrado."}), 404
    if pedido.status == 'ABANDONADO' and pedido.forma_pagamento == 'CARTAO_WHATSAPP':
        return jsonify({"sucesso": False, "mensagem": "Pedidos no cartão devem ser confirmados ou cancelados pelas ações administrativas."}), 409
    if pedido.status == 'CANCELADO' or status_novo not in status_validos:
        return jsonify({"sucesso": False, "mensagem": "Status inválido para este pedido."}), 409
    if status_novo in {'PAGO', 'SEPARACAO', 'ENVIADO', 'CONCLUIDO'}:
        itens_pedido = json.loads(pedido.itens or '[]')
        subtotal = sum(float(item.get('preco') or 0) * int(item.get('quantidade') or 0) for item in itens_pedido)
        if subtotal < VALOR_MINIMO_ATACADO and not (pedido.usuario and pedido.usuario.pedido_sem_minimo):
            return jsonify({"sucesso": False, "mensagem": f"Não é possível confirmar o pedido abaixo do mínimo de R$ {VALOR_MINIMO_ATACADO:,.2f}."}), 409
    if status_novo == 'PAGO':
        return jsonify({"sucesso": False, "mensagem": "O status PAGO só é definido após a confirmação do pagamento pelo Mercado Pago."}), 409
    if status_novo in {'SEPARACAO', 'ENVIADO', 'CONCLUIDO'} and pedido.status not in {'PAGO', 'SEPARACAO', 'ENVIADO', 'CONCLUIDO'}:
        return jsonify({"sucesso": False, "mensagem": "Só é possível avançar o pedido após a confirmação do pagamento."}), 409
    status_anterior = pedido.status
    pedido.status = status_novo
    if status_novo == 'SEPARACAO' and status_anterior != 'SEPARACAO':
        maior_numero = db.session.query(db.func.max(Pedido.numero_separacao)).scalar() or 0
        pedido.numero_separacao = int(maior_numero) + 1
    elif status_novo in {'PAGO', 'SEPARACAO', 'ENVIADO', 'CONCLUIDO'}:
        garantir_numero_separacao(pedido)
    pedido.data_atualizacao = datetime.utcnow()
    db.session.commit()
    return jsonify({"sucesso": True})

@main_bp.route('/api/admin/pedidos/marcar-separacao-em-lote', methods=['POST'])
@role_required('admin', 'vendedora')
def api_admin_marcar_separacao_em_lote():
    if not session.get('admin_logado'):
        return jsonify({"sucesso": False, "mensagem": "Não autorizado."}), 403

    dados = request.get_json(silent=True) or {}
    ids_recebidos = dados.get('ids') if isinstance(dados, dict) else None
    resposta, status_code = _marcar_pedidos_separacao_em_lote(ids_recebidos)
    return jsonify(resposta), status_code


def _marcar_pedidos_separacao_em_lote(ids_recebidos):
    if not isinstance(ids_recebidos, list) or not ids_recebidos:
        return {"sucesso": False, "mensagem": "Selecione pelo menos um pedido válido."}, 400

    ids = []
    for valor in ids_recebidos:
        if isinstance(valor, bool) or not isinstance(valor, (int, str)) or not str(valor).isdigit() or int(valor) < 1:
            return {"sucesso": False, "mensagem": "A seleção contém um identificador de pedido inválido."}, 400
        pedido_id = int(valor)
        if pedido_id not in ids:
            ids.append(pedido_id)

    pedidos_encontrados = Pedido.query.filter(Pedido.id.in_(ids)).all()
    pedidos_por_id = {pedido.id: pedido for pedido in pedidos_encontrados}
    if len(pedidos_por_id) != len(ids):
        return {"sucesso": False, "mensagem": "Um ou mais pedidos selecionados não foram encontrados."}, 404
    pedidos = [pedidos_por_id[pedido_id] for pedido_id in ids]
    if any(pedido.status not in {'PAGO', 'SEPARACAO'} for pedido in pedidos):
        return {
            "sucesso": False,
            "mensagem": "Só é possível marcar pedidos pagos como separados. Atualize a esteira e tente novamente.",
        }, 409

    for pedido in pedidos:
        try:
            itens_pedido = json.loads(pedido.itens or '[]')
            subtotal = sum(float(item.get('preco') or 0) * int(item.get('quantidade') or 0) for item in itens_pedido)
        except (AttributeError, TypeError, ValueError, json.JSONDecodeError):
            return {"sucesso": False, "mensagem": f"Não foi possível validar os itens do pedido #{pedido.id}."}, 409
        if subtotal < VALOR_MINIMO_ATACADO and not (pedido.usuario and pedido.usuario.pedido_sem_minimo):
            return {"sucesso": False, "mensagem": f"O pedido #{pedido.id} está abaixo do mínimo de atacado."}, 409

    maior_numero = db.session.query(db.func.max(Pedido.numero_separacao)).scalar() or 0
    atualizados = []
    for pedido in pedidos:
        if pedido.status == 'PAGO':
            maior_numero += 1
            pedido.status = 'SEPARACAO'
            pedido.numero_separacao = int(maior_numero)
            pedido.data_atualizacao = datetime.utcnow()
        atualizados.append({
            "id": pedido.id,
            "numero_separacao": pedido.numero_separacao,
        })

    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Falha ao marcar pedidos como separados em lote.')
        return {"sucesso": False, "mensagem": "Não foi possível atualizar os pedidos agora."}, 500

    return {"sucesso": True, "atualizados": atualizados}, 200

@main_bp.route('/api/admin/pedidos/concluir-em-lote', methods=['POST'])
@role_required('admin', 'vendedora')
def api_admin_concluir_pedidos_em_lote():
    if not session.get('admin_logado'):
        return jsonify({"sucesso": False, "mensagem": "Não autorizado."}), 403

    dados = request.get_json(silent=True) or {}
    ids_recebidos = dados.get('ids')
    if not isinstance(ids_recebidos, list) or not ids_recebidos:
        return jsonify({"sucesso": False, "mensagem": "Selecione pelo menos um pedido válido."}), 400

    ids = []
    for valor in ids_recebidos:
        if isinstance(valor, bool) or not isinstance(valor, (int, str)) or not str(valor).isdigit() or int(valor) < 1:
            return jsonify({"sucesso": False, "mensagem": "A seleção contém um identificador de pedido inválido."}), 400
        pedido_id = int(valor)
        if pedido_id not in ids:
            ids.append(pedido_id)

    atualizados = []
    falhas = []
    for pedido_id in ids:
        pedido = db.session.get(Pedido, pedido_id)
        if not pedido:
            falhas.append({"id": pedido_id, "mensagem": "Pedido não encontrado."})
            continue
        if pedido.status not in STATUS_PEDIDOS_PAGOS:
            falhas.append({"id": pedido_id, "mensagem": "Só é possível concluir pedidos após a confirmação do pagamento."})
            continue

        try:
            itens_pedido = json.loads(pedido.itens or '[]')
            subtotal = sum(float(item.get('preco') or 0) * int(item.get('quantidade') or 0) for item in itens_pedido)
        except (AttributeError, TypeError, ValueError, json.JSONDecodeError):
            falhas.append({"id": pedido_id, "mensagem": "Não foi possível validar os itens deste pedido."})
            continue
        if subtotal < VALOR_MINIMO_ATACADO and not (pedido.usuario and pedido.usuario.pedido_sem_minimo):
            falhas.append({"id": pedido_id, "mensagem": f"Pedido abaixo do mínimo de R$ {VALOR_MINIMO_ATACADO:,.2f}."})
            continue

        pedido.status = 'CONCLUIDO'
        garantir_numero_separacao(pedido)
        pedido.data_atualizacao = datetime.utcnow()
        atualizados.append(pedido_id)

    if not atualizados:
        return jsonify({
            "sucesso": False,
            "mensagem": "Nenhum pedido selecionado pôde ser concluído.",
            "atualizados": [],
            "falhas": falhas,
        }), 409

    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Falha ao concluir pedidos em lote.')
        return jsonify({"sucesso": False, "mensagem": "Não foi possível concluir os pedidos agora."}), 500

    return jsonify({"sucesso": True, "atualizados": atualizados, "falhas": falhas})

@main_bp.route('/api/admin/pedidos/confirmar-pagamento', methods=['POST'])
@role_required('admin', 'vendedora')
def api_admin_confirmar_pagamento_pedido():
    if not session.get('admin_logado'):
        return jsonify({"sucesso": False, "mensagem": "Não autorizado."}), 403

    dados = request.get_json(silent=True) or {}
    pedido_ref = str(dados.get('id') or '').strip()
    forma_pagamento = str(dados.get('forma_pagamento') or '').upper()
    pedido = None
    carrinho_visitante = None

    if forma_pagamento not in {'MERCADO_PAGO', 'FORA_DO_SITE', 'CARTAO_WHATSAPP'}:
        return jsonify({"sucesso": False, "mensagem": "Selecione uma forma de pagamento válida."}), 400

    if pedido_ref.startswith('visitante-'):
        carrinho_id_texto = pedido_ref.removeprefix('visitante-')
        if not carrinho_id_texto.isdigit():
            return jsonify({"sucesso": False, "mensagem": "A referência do carrinho é inválida."}), 400
        carrinho_visitante = db.session.get(CarrinhoVisitante, int(carrinho_id_texto))
        if not carrinho_visitante:
            return jsonify({"sucesso": False, "mensagem": "Carrinho não encontrado."}), 404
        if carrinho_visitante.pedido_id:
            pedido = db.session.get(Pedido, carrinho_visitante.pedido_id)
    elif pedido_ref.isdigit():
        pedido = db.session.get(Pedido, int(pedido_ref))

    if carrinho_visitante is not None and carrinho_visitante.pedido_id and pedido is None:
        return jsonify({"sucesso": False, "mensagem": "Pedido não encontrado."}), 404
    if carrinho_visitante is not None and pedido is None:
        nome_cliente = re.sub(r'\s+', ' ', str(carrinho_visitante.nome_cliente or '').strip())
        whatsapp = re.sub(r'\D', '', str(carrinho_visitante.whatsapp or ''))
        if not nome_cliente:
            return jsonify({"sucesso": False, "mensagem": "Informe o nome do cliente antes de confirmar o pagamento."}), 400
        if len(whatsapp) < 10:
            return jsonify({"sucesso": False, "mensagem": "Informe o WhatsApp do cliente antes de confirmar o pagamento."}), 400

        try:
            itens, reservas = _itens_para_pedido_admin(json.loads(carrinho_visitante.itens or '[]'))
        except (TypeError, json.JSONDecodeError, ValueError) as erro:
            mensagem = str(erro) if isinstance(erro, ValueError) else "Os itens deste carrinho estão inválidos."
            return jsonify({"sucesso": False, "mensagem": mensagem}), 409

        usuario = next((
            usuario for usuario in Usuario.query.all()
            if re.sub(r'\D', '', usuario.whatsapp or '') == whatsapp
        ), None)
        if not usuario:
            usuario = Usuario(
                nome=nome_cliente,
                email=f'pedido-admin+{secrets.token_hex(12)}@clientes.leyly.local',
                senha=generate_password_hash(secrets.token_urlsafe(32), method='pbkdf2:sha256'),
                whatsapp=whatsapp,
            )
            db.session.add(usuario)
            db.session.flush()

        pedido = Pedido(
            usuario_id=usuario.id,
            nome_cliente=nome_cliente,
            status='ABERTO',
            forma_pagamento=forma_pagamento,
            frete_tipo=carrinho_visitante.frete_tipo,
            frete_estimado=carrinho_visitante.frete_estimado or 0,
            itens=json.dumps(itens, ensure_ascii=False),
            criado_em=datetime.utcnow(),
            data_atualizacao=datetime.utcnow(),
            ultima_atividade_cliente_em=datetime.utcnow(),
        )
        db.session.add(pedido)
        db.session.flush()

        try:
            for reserva in reservas.values():
                if atualizar_estoque_variante(
                    reserva['produto'],
                    reserva['cor'],
                    reserva['tamanho'],
                    -reserva['quantidade'],
                    origem='PEDIDO',
                    motivo='Pagamento confirmado pelo administrador',
                    pedido_id=pedido.id,
                    usuario_id=usuario.id,
                ) is None:
                    raise ValueError(
                        f"Não foi possível reservar {reserva['produto'].nome} "
                        f"({reserva['cor'] or 'Cor não definida'}, {reserva['tamanho']})."
                    )
            carrinho_visitante.pedido_id = pedido.id
            carrinho_visitante.status = 'CONVERTIDO'
            carrinho_visitante.data_atualizacao = datetime.utcnow()
        except Exception:
            db.session.rollback()
            current_app.logger.exception('Falha ao vincular carrinho visitante %s.', carrinho_visitante.id)
            return jsonify({"sucesso": False, "mensagem": "Não foi possível converter o carrinho em pedido."}), 500
    if not pedido:
        return jsonify({"sucesso": False, "mensagem": "Pedido ou carrinho não encontrado."}), 404
    if carrinho_visitante is not None and pedido.status == 'PAGO':
        return jsonify({
            "sucesso": True,
            "mensagem": "Pagamento confirmado. O pedido está pronto para seguir para separação.",
            "pedido_id": pedido.id,
            "ja_confirmado": True,
        })
    pedido_cartao_abandonado = (
        pedido.status == 'ABANDONADO'
        and pedido.forma_pagamento == 'CARTAO_WHATSAPP'
    )
    if pedido.status not in {'ABERTO', 'PAGAMENTO', 'PENDENTE', 'ABANDONADO', 'CANCELADO', 'EXPIRADO'} and not pedido_cartao_abandonado:
        return jsonify({"sucesso": False, "mensagem": "Só é possível confirmar o pagamento de pedidos abertos, aguardando pagamento ou recuperáveis pela gestão."}), 409
    if forma_pagamento not in {'MERCADO_PAGO', 'FORA_DO_SITE', 'CARTAO_WHATSAPP'}:
        return jsonify({"sucesso": False, "mensagem": "Selecione uma forma de pagamento válida."}), 400
    if pedido_cartao_abandonado and forma_pagamento != 'CARTAO_WHATSAPP':
        return jsonify({"sucesso": False, "mensagem": "Este pedido deve ser confirmado como pagamento com cartão."}), 400

    try:
        itens = json.loads(pedido.itens or '[]')
    except (AttributeError, TypeError, ValueError, json.JSONDecodeError):
        itens = []

    subtotal_centavos = 0
    possui_item_valido = False
    todos_os_precos_validos = True
    if isinstance(itens, list):
        for item in itens:
            if not isinstance(item, dict):
                continue
            try:
                quantidade = int(item.get('quantidade') or 0)
                preco = float(item.get('preco') or 0)
            except (TypeError, ValueError):
                continue
            if quantidade <= 0:
                continue
            possui_item_valido = True
            if preco > 0:
                subtotal_centavos += round(preco * 100) * quantidade
            else:
                todos_os_precos_validos = False

    try:
        valor_pedido_centavos = round(float(pedido.valor_total or 0) * 100)
    except (TypeError, ValueError):
        valor_pedido_centavos = 0

    if not todos_os_precos_validos or not possui_item_valido:
        if valor_pedido_centavos > 0:
            subtotal_centavos = valor_pedido_centavos

    if not possui_item_valido:
        try:
            valor_pedido = float(pedido.valor_total or 0)
        except (TypeError, ValueError):
            valor_pedido = 0
        subtotal_centavos = round(valor_pedido * 100)

    if subtotal_centavos <= 0:
        subtotal_centavos = round(float(pedido.valor_total_pix or pedido.valor_total or 0) * 100)

    if subtotal_centavos < round(VALOR_MINIMO_ATACADO * 100) and not pedido.usuario.pedido_sem_minimo:
        return jsonify({"sucesso": False, "mensagem": f"Não é possível confirmar o pedido abaixo do mínimo de R$ {VALOR_MINIMO_ATACADO:,.2f}."}), 409

    pedido.status = 'PAGO'
    pedido.forma_pagamento = forma_pagamento
    pedido.data_pagamento = datetime.utcnow()
    pedido.data_atualizacao = pedido.data_pagamento
    garantir_numero_separacao(pedido)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Falha ao confirmar o pagamento do pedido %s.', pedido.id)
        return jsonify({"sucesso": False, "mensagem": "Não foi possível confirmar o pagamento do pedido."}), 500
    return jsonify({
        "sucesso": True,
        "mensagem": "Pagamento confirmado. O pedido está pronto para seguir para separação.",
        "pedido_id": pedido.id,
        "ja_confirmado": False,
    })

def itens_colados_para_edicao(texto):
    if not isinstance(texto, str) or not texto.strip():
        raise ValueError('Cole pelo menos um item do pedido.')

    itens = []
    padrao = re.compile(
        r'^\s*[-*•]?\s*(?P<quantidade>\d+)\s*[x×]\s*'
        r'(?P<nome>.+?)\s*·\s*REF\s*(?P<referencia>[^·]+?)\s*·\s*'
        r'(?P<cor>.+?)\s*/\s*(?P<tamanho>.+?)\s*'
        r'(?:—|–|-)\s*preço histórico indisponível\s*$',
        re.IGNORECASE,
    )
    for numero_linha, linha in enumerate(texto.splitlines(), start=1):
        if not linha.strip():
            continue
        correspondencia = padrao.fullmatch(linha)
        if not correspondencia:
            raise ValueError(f'Linha {numero_linha}: formato inválido. Use quantidade × produto · REF código · cor / tamanho — preço histórico indisponível.')

        dados_linha = correspondencia.groupdict()
        quantidade = int(dados_linha['quantidade'])
        if quantidade <= 0:
            raise ValueError(f'Linha {numero_linha}: a quantidade deve ser maior que zero.')

        referencia = dados_linha['referencia'].strip()
        produto = Produto.query.filter(
            db.func.lower(Produto.codigo) == referencia.casefold()
        ).first()
        if not produto:
            raise ValueError(f'Linha {numero_linha}: não foi encontrado produto com a referência {referencia}.')

        cor = dados_linha['cor'].strip()
        tamanho = dados_linha['tamanho'].strip()
        variante = next(
            (variante for variante in variantes_do_produto(produto)
             if chave_cor(variante.get('cor')) == chave_cor(cor)),
            None,
        )
        tamanho_catalogo = next(
            (item for item in (variante or {}).get('tamanhos', [])
             if str(item.get('nome') or '').casefold() == tamanho.casefold()),
            None,
        )
        if not variante or not tamanho_catalogo:
            raise ValueError(
                f'Linha {numero_linha}: {produto.nome} (REF {referencia}) não possui a variação {cor} / {tamanho}.'
            )
        preco = float(tamanho_catalogo.get('preco') or produto.preco or 0)
        if preco <= 0:
            raise ValueError(f'Linha {numero_linha}: a variação {cor} / {tamanho} não tem preço cadastrado.')

        itens.append({
            'id': produto.id,
            'nome': produto.nome,
            'cor': variante.get('cor'),
            'tamanho': tamanho_catalogo['nome'],
            'quantidade': quantidade,
        })

    if not itens:
        raise ValueError('Cole pelo menos um item do pedido.')
    return itens


def _itens_para_pedido_admin(itens_recebidos):
    if not isinstance(itens_recebidos, list) or not itens_recebidos:
        raise ValueError('Informe ao menos um item para emitir o pedido.')

    reservas = {}
    for item in itens_recebidos:
        if not isinstance(item, dict):
            raise ValueError('Há um item inválido na lista do pedido.')
        try:
            produto_id = int(item.get('id'))
            quantidade = int(item.get('quantidade') or 0)
        except (TypeError, ValueError) as erro:
            raise ValueError('Informe produtos e quantidades válidas.') from erro
        if produto_id <= 0 or quantidade <= 0:
            raise ValueError('Informe produtos e quantidades válidas.')

        produto = db.session.get(Produto, produto_id)
        if not produto:
            raise ValueError(f"O produto '{item.get('nome', 'selecionado')}' não está mais cadastrado.")
        if not produto.ativo:
            raise ValueError(f"O produto '{produto.nome}' está inativo.")

        cor = str(item.get('cor') or '').strip()
        tamanho_nome = str(item.get('tamanho') or '').strip()
        variante = next((
            variante for variante in variantes_do_produto(produto)
            if chave_cor(variante.get('cor')) == chave_cor(cor)
        ), None)
        tamanho = next((
            tamanho for tamanho in (variante or {}).get('tamanhos', [])
            if str(tamanho.get('nome') or '').strip().casefold() == tamanho_nome.casefold()
        ), None)
        if not tamanho:
            raise ValueError(
                f"A variação {produto.nome} ({cor or 'Cor não definida'}, "
                f"{tamanho_nome or 'tamanho não definido'}) não está disponível."
            )
        preco_unitario = float(tamanho.get('preco') or produto.preco or 0)
        if preco_unitario <= 0:
            raise ValueError(f"O produto '{produto.nome}' está sem preço.")

        chave = (produto.id, chave_cor(cor), tamanho_nome.casefold())
        reserva = reservas.setdefault(chave, {
            'produto': produto,
            'cor': variante.get('cor'),
            'tamanho': str(tamanho.get('nome') or tamanho_nome),
            'quantidade': 0,
            'preco': preco_unitario,
        })
        reserva['quantidade'] += quantidade

    itens_normalizados = []
    for reserva in reservas.values():
        produto = reserva['produto']
        variante = next((
            variante for variante in variantes_do_produto(produto)
            if chave_cor(variante.get('cor')) == chave_cor(reserva['cor'])
        ), None)
        tamanho = next((
            tamanho for tamanho in (variante or {}).get('tamanhos', [])
            if str(tamanho.get('nome') or '').casefold() == str(reserva['tamanho']).casefold()
        ), None)
        estoque_disponivel = int((tamanho or {}).get('estoque') or 0)
        if reserva['quantidade'] > estoque_disponivel:
            raise ValueError(
                f"Estoque insuficiente para {produto.nome} "
                f"({reserva['cor'] or 'Cor não definida'}, {reserva['tamanho']}). "
                f"Disponível: {estoque_disponivel}."
            )
        itens_normalizados.append({
            'id': produto.id,
            'nome': produto.nome,
            'codigo': produto.codigo or '-',
            'referencia': produto.codigo or '-',
            'cor': reserva['cor'],
            'tamanho': reserva['tamanho'],
            **precos_para_venda(produto, reserva['preco']),
            'imagem': produto.imagem_url,
            'quantidade': reserva['quantidade'],
        })

    return itens_normalizados, reservas


@main_bp.route('/api/admin/pedidos/criar', methods=['POST'])
@role_required('admin', 'vendedora')
def api_admin_criar_pedido():
    if not session.get('admin_logado'):
        return jsonify({"sucesso": False, "mensagem": "Não autorizado."}), 403
    dados = request.get_json(silent=True) or {}
    nome_cliente = re.sub(r'\s+', ' ', str(dados.get('nome_cliente') or '').strip())
    whatsapp = re.sub(r'\D', '', str(dados.get('whatsapp') or ''))
    endereco = str(dados.get('endereco') or '').strip()
    observacao = str(dados.get('observacao') or '').strip()
    frete_tipo = normalizar_tipo_frete(dados.get('frete_tipo'), 'Não selecionado')
    status_pagamento = str(dados.get('status_pagamento') or 'PENDENTE').strip().upper()

    if not nome_cliente or len(nome_cliente) > 100:
        return jsonify({"sucesso": False, "mensagem": "Informe o nome do cliente com até 100 caracteres."}), 400
    if whatsapp and (len(whatsapp) < 10 or len(whatsapp) > 15):
        return jsonify({"sucesso": False, "mensagem": "Informe um WhatsApp válido ou deixe o campo vazio."}), 400
    if len(endereco) > 255:
        return jsonify({"sucesso": False, "mensagem": "O endereço deve ter no máximo 255 caracteres."}), 400
    if len(observacao) > 2000:
        return jsonify({"sucesso": False, "mensagem": "A observação deve ter no máximo 2000 caracteres."}), 400
    if status_pagamento not in {'PENDENTE', 'PAGO', 'FORA_DO_SITE', 'CARTAO'}:
        return jsonify({"sucesso": False, "mensagem": "Selecione uma condição de pagamento válida."}), 400

    try:
        itens, reservas = _itens_para_pedido_admin(dados.get('itens'))
    except ValueError as erro:
        return jsonify({"sucesso": False, "mensagem": str(erro)}), 400

    usuario = next((
        usuario for usuario in Usuario.query.all()
        if whatsapp and re.sub(r'\D', '', usuario.whatsapp or '') == whatsapp
    ), None)
    if not usuario:
        usuario = Usuario(
            nome=nome_cliente,
            email=f'pedido-admin+{secrets.token_hex(12)}@clientes.leyly.local',
            senha=generate_password_hash(secrets.token_urlsafe(32), method='pbkdf2:sha256'),
            whatsapp=whatsapp or None,
        )
        db.session.add(usuario)
        db.session.flush()

    status = 'PAGO' if status_pagamento in {'PAGO', 'FORA_DO_SITE'} else 'PAGAMENTO'
    forma_pagamento = {
        'PENDENTE': 'MERCADO_PAGO',
        'PAGO': 'MERCADO_PAGO',
        'FORA_DO_SITE': 'FORA_DO_SITE',
        'CARTAO': 'CARTAO_WHATSAPP',
    }[status_pagamento]
    pedido = Pedido(
        usuario_id=usuario.id,
        nome_cliente=nome_cliente,
        status=status,
        forma_pagamento=forma_pagamento,
        frete_tipo=frete_tipo,
        frete_estimado=taxa_excursao_centavos(frete_tipo) / 100,
        endereco=endereco or None,
        observacao=observacao or None,
        itens=json.dumps(itens, ensure_ascii=False),
        criado_em=datetime.utcnow(),
        data_atualizacao=datetime.utcnow(),
        ultima_atividade_cliente_em=datetime.utcnow(),
    )
    db.session.add(pedido)
    db.session.flush()

    try:
        for reserva in reservas.values():
            if atualizar_estoque_variante(
                reserva['produto'],
                reserva['cor'],
                reserva['tamanho'],
                -reserva['quantidade'],
                origem='PEDIDO',
                motivo='Pedido emitido pelo administrador',
                pedido_id=pedido.id,
                usuario_id=usuario.id,
            ) is None:
                raise ValueError(
                    f"Não foi possível reservar {reserva['produto'].nome} "
                    f"({reserva['cor'] or 'Cor não definida'}, {reserva['tamanho']})."
                )

        subtotal, total_pedido = recalcular_total_pedido(pedido)
        if status == 'PAGO':
            if subtotal < VALOR_MINIMO_ATACADO and not usuario.pedido_sem_minimo:
                raise ValueError(
                    f"O pedido pago não pode ficar abaixo do mínimo de R$ "
                    f"{VALOR_MINIMO_ATACADO:,.2f}."
                )
            pedido.data_pagamento = datetime.utcnow()
            garantir_numero_separacao(pedido)
        db.session.commit()
    except (TypeError, ValueError) as erro:
        db.session.rollback()
        return jsonify({"sucesso": False, "mensagem": str(erro)}), 409
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Falha ao emitir pedido pelo administrador.')
        return jsonify({"sucesso": False, "mensagem": "Não foi possível emitir o pedido."}), 500

    return jsonify({
        "sucesso": True,
        "pedido_id": pedido.id,
        "status": pedido.status,
        "total": subtotal,
        "total_pedido": total_pedido,
    }), 201


@main_bp.route('/api/admin/pedidos/editar', methods=['POST'])
@role_required('admin', 'vendedora')
def api_admin_editar_pedido():
    if not session.get('admin_logado'):
        return jsonify({"sucesso": False, "mensagem": "Não autorizado."}), 403
    dados = request.get_json(silent=True) or {}
    pedido = db.session.get(Pedido, dados.get('id'))
    if not pedido:
        return jsonify({"sucesso": False, "mensagem": "Pedido não encontrado."}), 404
    pedido_recuperavel = pedido.status in {'CANCELADO', 'EXPIRADO', 'ABANDONADO'}
    if pedido.status not in STATUS_PEDIDO_EDITAVEIS and not pedido_recuperavel:
        return jsonify({"sucesso": False, "mensagem": "Este pedido não pode mais ser editado."}), 409

    endereco = dados.get('endereco', pedido.endereco or '')
    frete_tipo = dados.get('frete_tipo', pedido.frete_tipo or '')
    nome_cliente = dados.get('nome_cliente', pedido.nome_cliente or (pedido.usuario.nome if pedido.usuario else ''))
    observacao = dados.get('observacao', pedido.observacao or '')
    quantidades = dados.get('quantidades')
    if not isinstance(endereco, str) or len(endereco) > 255:
        return jsonify({"sucesso": False, "mensagem": "O endereço deve ter no máximo 255 caracteres."}), 400
    if not isinstance(frete_tipo, str) or len(frete_tipo) > 100:
        return jsonify({"sucesso": False, "mensagem": "A forma de envio deve ter no máximo 100 caracteres."}), 400
    if not isinstance(nome_cliente, str) or not nome_cliente.strip() or len(nome_cliente.strip()) > 100:
        return jsonify({"sucesso": False, "mensagem": "Informe o nome do cliente com até 100 caracteres."}), 400
    if not isinstance(observacao, str) or len(observacao) > 2000:
        return jsonify({"sucesso": False, "mensagem": "A observação deve ter no máximo 2000 caracteres."}), 400

    try:
        itens_antigos = json.loads(pedido.itens or '[]')
    except (TypeError, json.JSONDecodeError):
        return jsonify({"sucesso": False, "mensagem": "Os itens atuais do pedido estão inválidos."}), 409

    itens_colados = 'itens_texto' in dados
    if itens_colados:
        try:
            itens_solicitados = itens_colados_para_edicao(dados.get('itens_texto'))
        except ValueError as erro:
            return jsonify({"sucesso": False, "mensagem": str(erro)}), 400
    elif 'itens' in dados:
        itens_solicitados = dados.get('itens')
        if not isinstance(itens_solicitados, list):
            return jsonify({"sucesso": False, "mensagem": "A lista de itens enviada é inválida."}), 400
    elif quantidades is not None:
        if not isinstance(quantidades, list) or len(quantidades) != len(itens_antigos):
            return jsonify({"sucesso": False, "mensagem": "A lista de quantidades não corresponde aos itens do pedido."}), 400
        itens_solicitados = [
            {**item, 'quantidade': quantidade}
            for item, quantidade in zip(itens_antigos, quantidades)
        ]
    else:
        itens_solicitados = [dict(item) for item in itens_antigos]

    itens_antigos_por_chave = {}
    for item_antigo in itens_antigos:
        try:
            produto_id_antigo = int(item_antigo['id'])
            quantidade_antiga = int(item_antigo.get('quantidade') or 0)
            cor_antiga = item_antigo.get('cor')
            tamanho_antigo = str(item_antigo.get('tamanho') or '').strip()
        except (KeyError, TypeError, ValueError):
            return jsonify({"sucesso": False, "mensagem": "Um item existente no pedido está inválido."}), 409
        if quantidade_antiga <= 0 or not tamanho_antigo:
            return jsonify({"sucesso": False, "mensagem": "Um item existente no pedido está inválido."}), 409
        chave_antiga = (produto_id_antigo, chave_cor(cor_antiga), tamanho_antigo.casefold())
        entrada_antiga = itens_antigos_por_chave.setdefault(chave_antiga, {
            'item': dict(item_antigo),
            'quantidade': 0,
            'cor': cor_antiga,
            'tamanho': tamanho_antigo,
        })
        entrada_antiga['quantidade'] += quantidade_antiga

    itens_solicitados_por_chave = {}
    for item_solicitado in itens_solicitados:
        if not isinstance(item_solicitado, dict):
            return jsonify({"sucesso": False, "mensagem": "Um item enviado para edição é inválido."}), 400
        produto_id = item_solicitado.get('id')
        quantidade = item_solicitado.get('quantidade')
        tamanho = str(item_solicitado.get('tamanho') or '').strip()
        cor = item_solicitado.get('cor')
        if isinstance(produto_id, bool) or not str(produto_id or '').isdigit():
            return jsonify({"sucesso": False, "mensagem": "Selecione um produto válido."}), 400
        if isinstance(quantidade, bool) or not (
            isinstance(quantidade, int)
            or isinstance(quantidade, str) and quantidade.strip().isdigit()
        ):
            return jsonify({"sucesso": False, "mensagem": "Informe quantidades inteiras válidas."}), 400
        quantidade = int(quantidade)
        if quantidade < 0:
            return jsonify({"sucesso": False, "mensagem": "As quantidades não podem ser negativas."}), 400
        if not tamanho or cor is not None and not isinstance(cor, str):
            return jsonify({"sucesso": False, "mensagem": "Selecione uma cor e um tamanho válidos."}), 400
        if quantidade == 0:
            continue
        produto_id = int(produto_id)
        chave = (produto_id, chave_cor(cor), tamanho.casefold())
        entrada = itens_solicitados_por_chave.setdefault(chave, {
            'cor': cor,
            'tamanho': tamanho,
            'quantidade': 0,
        })
        entrada['quantidade'] += quantidade

    if not itens_solicitados_por_chave:
        return jsonify({"sucesso": False, "mensagem": "Mantenha ao menos um item no pedido."}), 400

    itens_novos = []
    alteracoes_estoque = {}
    chaves_finais = set(itens_solicitados_por_chave)
    for chave, entrada in itens_solicitados_por_chave.items():
        produto_id, _, _ = chave
        quantidade_nova = entrada['quantidade']
        entrada_antiga = itens_antigos_por_chave.get(chave)
        quantidade_antiga = entrada_antiga['quantidade'] if entrada_antiga else 0
        delta = quantidade_nova - quantidade_antiga
        produto = db.session.get(Produto, produto_id)

        if delta == 0 and entrada_antiga:
            item_novo = dict(entrada_antiga['item'])
            if itens_colados:
                if not produto:
                    return jsonify({"sucesso": False, "mensagem": "Um dos produtos colados não está mais cadastrado."}), 409
                variante = next((
                    variante for variante in variantes_do_produto(produto)
                    if chave_cor(variante.get('cor')) == chave[1]
                ), None)
                tamanho_produto = next((
                    tamanho for tamanho in (variante or {}).get('tamanhos', [])
                    if str(tamanho.get('nome') or '').casefold() == chave[2]
                ), None)
                if not tamanho_produto:
                    return jsonify({"sucesso": False, "mensagem": f"A variação do produto {produto.nome} não está mais disponível no catálogo."}), 409
                item_novo.update({
                    'id': produto.id,
                    'nome': produto.nome,
                    'cor': variante.get('cor'),
                    'tamanho': tamanho_produto['nome'],
                    **precos_para_venda(produto, tamanho_produto.get('preco') or produto.preco),
                    'imagem': produto.imagem_url,
                    'codigo': produto.codigo or '-',
                    'referencia': produto.codigo or '-',
                })
            item_novo['quantidade'] = quantidade_nova
            itens_novos.append(item_novo)
            continue
        if not produto:
            return jsonify({"sucesso": False, "mensagem": "Um dos produtos selecionados não está mais cadastrado."}), 409
        if delta > 0 and not produto.ativo:
            return jsonify({"sucesso": False, "mensagem": f"O produto '{produto.nome}' está inativo e não pode ser adicionado ao pedido."}), 409

        variante = next((
            variante for variante in variantes_do_produto(produto)
            if chave_cor(variante.get('cor')) == chave[1]
        ), None)
        tamanho_produto = next((
            tamanho for tamanho in (variante or {}).get('tamanhos', [])
            if str(tamanho.get('nome') or '').casefold() == chave[2]
        ), None)
        if not tamanho_produto:
            return jsonify({"sucesso": False, "mensagem": f"A variação {produto.nome} ({entrada['cor'] or 'Cor não definida'}, {entrada['tamanho']}) não está mais disponível no catálogo."}), 409

        alteracoes_estoque[chave] = {
            'produto': produto,
            'cor': variante.get('cor'),
            'tamanho': tamanho_produto['nome'],
            'delta': delta,
            'estoque': int(tamanho_produto.get('estoque') or 0),
        }
        if entrada_antiga:
            item_novo = dict(entrada_antiga['item'])
        else:
            item_novo = {
                'id': produto.id,
                'nome': produto.nome,
                'cor': variante.get('cor'),
                'tamanho': tamanho_produto['nome'],
                'preco': float(tamanho_produto.get('preco') or produto.preco),
                'imagem': produto.imagem_url,
                'codigo': produto.codigo,
            }
        if delta > 0:
            item_novo.update({
                'id': produto.id,
                'nome': produto.nome,
                'cor': variante.get('cor'),
                'tamanho': tamanho_produto['nome'],
                **precos_para_venda(produto, tamanho_produto.get('preco') or produto.preco),
                'imagem': produto.imagem_url,
                'codigo': produto.codigo or '-',
                'referencia': produto.codigo or '-',
            })
        item_novo['quantidade'] = quantidade_nova
        itens_novos.append(item_novo)

    for chave, entrada_antiga in itens_antigos_por_chave.items():
        if chave in chaves_finais:
            continue
        produto = db.session.get(Produto, chave[0])
        if not produto:
            return jsonify({"sucesso": False, "mensagem": f"O produto {entrada_antiga['item'].get('nome', '')} não está mais cadastrado e seu estoque não pode ser atualizado."}), 409
        variante = next((
            variante for variante in variantes_do_produto(produto)
            if chave_cor(variante.get('cor')) == chave[1]
        ), None)
        tamanho_produto = next((
            tamanho for tamanho in (variante or {}).get('tamanhos', [])
            if str(tamanho.get('nome') or '').casefold() == chave[2]
        ), None)
        if not tamanho_produto:
            return jsonify({"sucesso": False, "mensagem": f"A variação do produto {entrada_antiga['item'].get('nome', '')} não está mais disponível para devolução ao estoque."}), 409
        alteracoes_estoque[chave] = {
            'produto': produto,
            'cor': variante.get('cor'),
            'tamanho': tamanho_produto['nome'],
            'delta': -entrada_antiga['quantidade'],
            'estoque': int(tamanho_produto.get('estoque') or 0),
        }

    subtotal_novo, _ = recalcular_total_pedido(pedido, itens_novos)
    if pedido.status in {'PAGO', 'SEPARACAO'} and subtotal_novo < VALOR_MINIMO_ATACADO and not pedido.usuario.pedido_sem_minimo:
        return jsonify({"sucesso": False, "mensagem": f"O pedido confirmado não pode ficar abaixo do mínimo de R$ {VALOR_MINIMO_ATACADO:,.2f}."}), 409
    for alteracao in alteracoes_estoque.values():
        if not pedido_recuperavel and alteracao['delta'] > alteracao['estoque']:
            return jsonify({"sucesso": False, "mensagem": f"Estoque insuficiente para {alteracao['produto'].nome} ({alteracao['cor'] or 'Cor não definida'}, {alteracao['tamanho']}). Disponível: {alteracao['estoque']}."}), 409

    try:
        if not pedido_recuperavel:
            for alteracao in alteracoes_estoque.values():
                atualizar_estoque_variante(
                    alteracao['produto'],
                    alteracao['cor'],
                    alteracao['tamanho'],
                    -alteracao['delta'],
                    origem='AJUSTE_ADMIN',
                    motivo='Edição do pedido pelo administrador',
                    pedido_id=pedido.id,
                )
        pedido.itens = json.dumps(itens_novos, ensure_ascii=False)
        frete_tipo_anterior = pedido.frete_tipo
        pedido.frete_estimado = max(0, float(pedido.frete_estimado or 0))
        pedido.endereco = endereco.strip() or None
        pedido.frete_tipo = frete_tipo.strip() or 'Não selecionado'
        if taxa_excursao_centavos(pedido.frete_tipo):
            pedido.frete_estimado = taxa_excursao_centavos(pedido.frete_tipo) / 100
        elif frete_tipo_anterior == 'Excursão':
            pedido.frete_estimado = 0
        pedido.nome_cliente = nome_cliente.strip()
        pedido.observacao = observacao.strip() or None
        _, total_pedido = recalcular_total_pedido(pedido)
        pedido.data_atualizacao = datetime.utcnow()
        db.session.commit()
    except (TypeError, ValueError) as erro:
        db.session.rollback()
        return jsonify({"sucesso": False, "mensagem": str(erro)}), 400
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Falha ao editar pedido %s.', pedido.id)
        return jsonify({"sucesso": False, "mensagem": "Não foi possível salvar as alterações do pedido."}), 500

    return jsonify({
        "sucesso": True,
        "itens": itens_novos,
        "subtotal": subtotal_novo,
        "total": pedido.valor_total,
        "total_pedido": total_pedido,
    })

@main_bp.route('/api/admin/pedidos/cancelar', methods=['POST'])
@role_required('admin', 'vendedora')
def api_admin_cancelar_pedido():
    if not session.get('admin_logado'):
        return jsonify({"sucesso": False, "mensagem": "Não autorizado."}), 403
    dados = request.get_json(silent=True) or {}
    pedido = db.session.get(Pedido, dados.get('id'))
    if not pedido:
        return jsonify({"sucesso": False, "mensagem": "Pedido não encontrado."}), 404
    if pedido.status == 'CANCELADO' and pedido.forma_pagamento == 'CARTAO_WHATSAPP':
        return jsonify({"sucesso": False, "mensagem": "Este pedido no cartão foi cancelado. Volte à loja para montar uma nova sacola."}), 409
    if pedido.status == 'CANCELADO':
        return jsonify({"sucesso": False, "mensagem": "Este pedido já foi cancelado."}), 409
    if pedido.status in {'ENVIADO', 'CONCLUIDO'}:
        return jsonify({"sucesso": False, "mensagem": "Não é possível cancelar um pedido enviado ou concluído."}), 409
    pedido_cartao_abandonado = (
        pedido.status == 'ABANDONADO'
        and pedido.forma_pagamento == 'CARTAO_WHATSAPP'
    )
    if pedido.status not in STATUS_PEDIDO_EDITAVEIS and not pedido_cartao_abandonado:
        return jsonify({"sucesso": False, "mensagem": "Este pedido não pode ser cancelado."}), 409

    try:
        itens_sem_estorno = []
        if pedido.status in STATUS_PEDIDO_EDITAVEIS or pedido_cartao_abandonado:
            for item in json.loads(pedido.itens or '[]'):
                try:
                    produto_id = int(item.get('id'))
                except (TypeError, ValueError):
                    produto_id = None
                produto = db.session.get(Produto, produto_id) if produto_id is not None else None
                estoque_atualizado = produto and atualizar_estoque_variante(
                    produto,
                    item.get('cor'),
                    item.get('tamanho'),
                    int(item.get('quantidade') or 0),
                    origem='AJUSTE_ADMIN',
                    motivo='Cancelamento do pedido',
                    pedido_id=pedido.id,
                    usuario_id=pedido.usuario_id,
                )
                if estoque_atualizado is None:
                    nome_item = str(item.get('nome') or 'um item').strip()
                    cor_item = str(item.get('cor') or 'cor não informada').strip()
                    tamanho_item = str(item.get('tamanho') or 'tamanho não informado').strip()
                    descricao_item = f'{nome_item} ({cor_item}, {tamanho_item})'
                    itens_sem_estorno.append(descricao_item)
                    current_app.logger.warning(
                        'Estoque não estornado ao cancelar pedido %s: %s (produto id %s).',
                        pedido.id,
                        descricao_item,
                        item.get('id'),
                    )
        pedido.status = 'CANCELADO'
        pedido.data_atualizacao = datetime.utcnow()
        db.session.commit()
    except (TypeError, ValueError, json.JSONDecodeError) as erro:
        db.session.rollback()
        return jsonify({"sucesso": False, "mensagem": str(erro)}), 409
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Falha ao cancelar pedido %s.', pedido.id)
        return jsonify({"sucesso": False, "mensagem": "Não foi possível cancelar o pedido."}), 500

    mensagem = 'Pedido cancelado.'
    if itens_sem_estorno:
        mensagem += ' Atenção: não foi possível estornar o estoque de ' + '; '.join(itens_sem_estorno) + '.'
    if pedido.valor_total:
        mensagem += ' Se o pagamento foi recebido, faça o estorno fora do sistema.'
    return jsonify({"sucesso": True, "mensagem": mensagem})

@main_bp.route('/admin/pedido/<int:id>/recuperar', methods=['POST'])
@role_required('admin', 'vendedora')
def admin_recuperar_pedido_pago(id):
    pedido = Pedido.query.filter_by(id=id).with_for_update().first()
    if not pedido:
        return jsonify({"success": False, "mensagem": "Pedido não encontrado."}), 404
    if pedido.status not in {'CANCELADO', 'EXPIRADO', 'ABANDONADO', 'ABERTO', 'PAGAMENTO', 'PENDENTE'}:
        return jsonify({
            "success": False,
            "mensagem": "Somente pedidos não pagos, cancelados, expirados, abandonados ou em andamento podem ser recuperados.",
        }), 409
    if pedido.status == 'ABANDONADO' and pedido.forma_pagamento == 'CARTAO_WHATSAPP':
        return jsonify({
            "success": False,
            "mensagem": "Pedidos no cartão aguardam confirmação ou cancelamento administrativo.",
        }), 409
    if pedido.status in STATUS_PEDIDOS_PAGOS or pedido.data_pagamento or pedido.numero_separacao:
        return jsonify({
            "success": False,
            "mensagem": "Este pedido já possui pagamento confirmado e não pode ser recuperado.",
        }), 409

    dados = request.get_json(silent=True) or {}
    if 'itens' in dados:
        itens_override = dados.get('itens')
        if not isinstance(itens_override, list) or not itens_override:
            return jsonify({"success": False, "mensagem": "Mantenha ao menos um item no pedido."}), 400

        itens_normalizados = []
        saidas_override = {}
        for item in itens_override:
            if not isinstance(item, dict):
                return jsonify({"success": False, "mensagem": "Um item enviado para recuperação é inválido."}), 400
            try:
                produto_id = int(item.get('id'))
                quantidade = int(item.get('quantidade') or 0)
            except (TypeError, ValueError):
                return jsonify({"success": False, "mensagem": "Há um produto ou quantidade inválida no pedido."}), 400
            tamanho = str(item.get('tamanho') or '').strip()
            cor = item.get('cor')
            if produto_id <= 0 or quantidade <= 0 or not tamanho:
                return jsonify({"success": False, "mensagem": "Selecione produtos, cores e tamanhos válidos."}), 400

            produto = db.session.get(Produto, produto_id)
            if not produto or not produto.ativo:
                return jsonify({"success": False, "mensagem": f"O produto '{item.get('nome', 'selecionado')}' está indisponível."}), 409
            variante = next((
                variante for variante in variantes_do_produto(produto)
                if chave_cor(variante.get('cor')) == chave_cor(cor)
            ), None)
            tamanho_configurado = next((
                tamanho_configurado for tamanho_configurado in (variante or {}).get('tamanhos', [])
                if str(tamanho_configurado.get('nome') or '').casefold() == tamanho.casefold()
            ), None)
            if not tamanho_configurado:
                return jsonify({
                    "success": False,
                    "mensagem": f"A variação {produto.nome} ({cor or 'Cor não definida'}, {tamanho}) não está mais disponível.",
                }), 409

            chave = (produto_id, chave_cor(variante.get('cor')), tamanho_configurado['nome'].casefold())
            entrada = saidas_override.setdefault(chave, {
                'produto': produto,
                'cor': variante.get('cor'),
                'tamanho': tamanho_configurado['nome'],
                'quantidade': 0,
            })
            entrada['quantidade'] += quantidade

        for entrada in saidas_override.values():
            produto = entrada['produto']
            tamanho_configurado = next(
                tamanho for tamanho in next(
                    variante for variante in variantes_do_produto(produto)
                    if chave_cor(variante.get('cor')) == chave_cor(entrada['cor'])
                ).get('tamanhos', [])
                if str(tamanho.get('nome') or '').casefold() == entrada['tamanho'].casefold()
            )
            itens_normalizados.append({
                'id': produto.id,
                'nome': produto.nome,
                'cor': entrada['cor'],
                'tamanho': entrada['tamanho'],
                **precos_para_venda(produto, tamanho_configurado.get('preco') or produto.preco),
                'imagem': produto.imagem_url,
                'codigo': produto.codigo or '-',
                'referencia': produto.codigo or '-',
                'quantidade': entrada['quantidade'],
            })

        pedido.itens = json.dumps(itens_normalizados, ensure_ascii=False)
        recalcular_total_pedido(pedido)
        pedido.data_atualizacao = datetime.utcnow()

    if pedido.status in {'ABERTO', 'PAGAMENTO', 'PENDENTE'}:
        pedido.status = 'PAGAMENTO'
        pedido.payment_id = None
        pedido.pix_ativo = False
        pedido.pix_expira_em = None
        pedido.pix_expirado_em = None
        pedido.data_pagamento = None
        pedido.numero_separacao = None
        pedido.ultima_atividade_cliente_em = datetime.utcnow()
        pedido.data_atualizacao = pedido.ultima_atividade_cliente_em
        pedido.frete_estimado = taxa_excursao_centavos(pedido.frete_tipo) / 100
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            current_app.logger.exception('Falha ao reativar o pedido em andamento %s.', pedido.id)
            return jsonify({"success": False, "mensagem": "Não foi possível recuperar o pedido."}), 500
        return jsonify({
            "success": True,
            "warnings": [],
            "itens_recuperados": 0,
            "pedido_id": pedido.id,
            "status": pedido.status,
        })

    try:
        itens = json.loads(pedido.itens or '[]')
        if not isinstance(itens, list) or not itens:
            raise ValueError("Os itens deste pedido estão inválidos ou vazios.")

        saidas_por_variacao = {}
        itens_indisponiveis = []
        for item in itens:
            if not isinstance(item, dict):
                itens_indisponiveis.append("Há um item inválido no pedido.")
                continue
            try:
                produto_id = int(item.get('id'))
                quantidade = int(item.get('quantidade') or 0)
            except (TypeError, ValueError) as erro:
                itens_indisponiveis.append("Há um produto ou quantidade inválida no pedido.")
                continue
            tamanho = str(item.get('tamanho') or '').strip()
            if produto_id <= 0 or quantidade <= 0 or not tamanho:
                itens_indisponiveis.append("Há um produto, quantidade ou tamanho inválido no pedido.")
                continue

            produto = db.session.get(Produto, produto_id)
            if not produto:
                itens_indisponiveis.append(
                    f"O produto {item.get('nome', 'selecionado')} não está mais cadastrado."
                )
                continue
            if not produto.ativo:
                itens_indisponiveis.append(f"O produto '{produto.nome}' está inativo.")
                continue

            cor = item.get('cor')
            chave = (produto_id, chave_cor(cor), tamanho.casefold())
            if chave not in saidas_por_variacao:
                variante = next(
                    (variante for variante in variantes_do_produto(produto)
                     if chave_cor(variante.get('cor')) == chave[1]),
                    None,
                )
                tamanho_configurado = next(
                    (tamanho_configurado for tamanho_configurado in (variante or {}).get('tamanhos', [])
                     if tamanho_configurado['nome'].casefold() == chave[2]),
                    None,
                )
                if not tamanho_configurado:
                    itens_indisponiveis.append(
                        f"A variação de {produto.nome} ({cor or 'Cor não definida'}, {tamanho}) "
                        "não está mais disponível."
                    )
                    continue
                saidas_por_variacao[chave] = {
                    'produto': produto,
                    'cor': cor,
                    'tamanho': tamanho_configurado['nome'],
                    'quantidade': 0,
                    'estoque': int(tamanho_configurado.get('estoque') or 0),
                }
            saidas_por_variacao[chave]['quantidade'] += quantidade

        for chave, saida in list(saidas_por_variacao.items()):
            if saida['quantidade'] > saida['estoque']:
                itens_indisponiveis.append(
                    f"Estoque insuficiente para {saida['produto'].nome} "
                    f"({saida['cor'] or 'Cor não definida'}, {saida['tamanho']}). "
                    f"Solicitado: {saida['quantidade']}; disponível: {saida['estoque']}."
                )

        if itens_indisponiveis:
            db.session.rollback()
            return jsonify({
                "success": False,
                "error": "estoque_insuficiente",
                "message": (
                    "A recuperação foi bloqueada. Substitua as peças indisponíveis antes de tentar novamente. "
                    + " ".join(itens_indisponiveis)
                ),
                "itens_indisponiveis": itens_indisponiveis,
                "pedido_id": pedido.id,
            }), 409

        for saida in saidas_por_variacao.values():
            if atualizar_estoque_variante(
                saida['produto'],
                saida['cor'],
                saida['tamanho'],
                -saida['quantidade'],
                origem='AJUSTE_ADMIN',
                motivo='Recuperação de pedido pago após cancelamento',
                pedido_id=pedido.id,
                usuario_id=pedido.usuario_id,
            ) is None:
                raise ValueError(
                    f"Não foi possível deduzir o estoque de {saida['produto'].nome} "
                    f"({saida['cor'] or 'Cor não definida'}, {saida['tamanho']})."
                )

        pedido.status = 'PAGAMENTO'
        pedido.payment_id = None
        pedido.pix_ativo = False
        pedido.pix_expira_em = None
        pedido.pix_expirado_em = None
        pedido.data_pagamento = None
        pedido.numero_separacao = None
        pedido.criado_em = datetime.utcnow()
        pedido.ultima_atividade_cliente_em = datetime.utcnow()
        pedido.data_atualizacao = pedido.ultima_atividade_cliente_em
        pedido.frete_estimado = taxa_excursao_centavos(pedido.frete_tipo) / 100
        recalcular_total_pedido(pedido)
        db.session.commit()
    except (TypeError, ValueError, json.JSONDecodeError) as erro:
        db.session.rollback()
        return jsonify({"success": False, "mensagem": str(erro)}), 409
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Falha ao recuperar o pedido cancelado %s.', pedido.id)
        return jsonify({"success": False, "mensagem": "Não foi possível recuperar o pedido."}), 500

    return jsonify({
        "success": True,
        "warnings": [],
        "itens_recuperados": len(saidas_por_variacao),
        "pedido_id": pedido.id,
        "status": pedido.status,
        "itens": json.loads(pedido.itens or '[]'),
        "subtotal": recalcular_total_pedido(pedido)[0],
        "total_pedido": recalcular_total_pedido(pedido)[1],
    })


@main_bp.route('/admin/corrigir-precos-v0884', methods=['GET'])
@role_required('admin')
def admin_corrigir_precos_v0884():
    carrinho = db.session.get(CarrinhoVisitante, 884)
    pedido = carrinho.pedido if carrinho and carrinho.pedido_id else None

    if pedido is None:
        pedido = Pedido.query.filter(Pedido.observacao.ilike('%V-0884%')).first()

    if pedido is None:
        pedido = Pedido.query.filter(
            or_(
                Pedido.nome_cliente.ilike('%Ana Carolina Oliveira Porto%'),
                Pedido.usuario.has(
                    or_(
                        Usuario.nome.ilike('%Ana Carolina Oliveira Porto%'),
                        Usuario.whatsapp.ilike('%33988128478%'),
                    )
                ),
            )
        ).order_by(Pedido.id.desc()).first()

    if pedido is None:
        return '<h1>Pedido #V-0884 não encontrado no banco</h1>', 404

    try:
        itens = json.loads(pedido.itens or '[]')
    except (TypeError, json.JSONDecodeError):
        itens = []

    if not isinstance(itens, list):
        itens = []

    itens_atualizados = []
    itens_sem_preco = []
    origem_preco = {}

    for item in itens:
        if not isinstance(item, dict):
            continue

        quantidade = max(0, int(item.get('quantidade') or 0))
        preco_informado = item.get('preco_unitario')
        if preco_informado is None:
            preco_informado = item.get('preco')
        try:
            preco_informado = float(preco_informado or 0)
        except (TypeError, ValueError):
            preco_informado = 0

        produto = None
        produto_id = item.get('id')
        if str(produto_id or '').isdigit():
            produto = db.session.get(Produto, int(produto_id))

        referencia = str(item.get('referencia') or item.get('codigo') or '').strip()
        if produto is None and referencia:
            produto = Produto.query.filter(
                db.func.lower(db.func.trim(Produto.codigo)) == referencia.casefold()
            ).first()

        preco_catalogo = 0
        tamanho_nome = str(item.get('tamanho') or '').strip()
        cor_encontrada = item.get('cor')
        tamanho_encontrado = None

        if produto is not None:
            candidatos = []
            for variante in variantes_do_produto(produto):
                tamanho = next(
                    (
                        grade for grade in variante.get('tamanhos', [])
                        if str(grade.get('nome') or '').strip().casefold()
                        == tamanho_nome.casefold()
                    ),
                    None,
                )
                if tamanho:
                    candidatos.append((variante, tamanho))

            if len(candidatos) == 1:
                variante, tamanho_encontrado = candidatos[0]
                cor_encontrada = variante.get('cor') or cor_encontrada
            elif len(candidatos) > 1:
                cor_item = chave_cor(cor_encontrada)
                candidata = next(
                    (
                        par for par in candidatos
                        if chave_cor(par[0].get('cor')) == cor_item
                    ),
                    None,
                )
                if candidata:
                    variante, tamanho_encontrado = candidata
                    cor_encontrada = variante.get('cor') or cor_encontrada
            else:
                tamanho_encontrado = next(
                    (
                        grade for grade in grade_do_produto(produto)
                        if str(grade.get('nome') or '').strip().casefold()
                        == tamanho_nome.casefold()
                    ),
                    None,
                )

            if tamanho_encontrado:
                preco_base = (
                    float(tamanho_encontrado.get('preco') or 0)
                    or preco_tamanho(produto, tamanho_nome)
                    or float(produto.preco or 0)
                )
                if preco_base > 0:
                    preco_catalogo = float(precos_para_venda(produto, preco_base).get('preco') or 0)
            else:
                preco_base = preco_tamanho(produto, tamanho_nome) or float(produto.preco or 0)
                if preco_base > 0:
                    preco_catalogo = float(precos_para_venda(produto, preco_base).get('preco') or 0)

            item['id'] = produto.id
            item['nome'] = produto.nome
            item['referencia'] = produto.codigo or referencia
            item['codigo'] = produto.codigo or referencia
            item['imagem'] = produto.imagem_url
            if tamanho_encontrado:
                item['tamanho'] = tamanho_encontrado.get('nome') or tamanho_nome

            if cor_encontrada and str(cor_encontrada).strip():
                item['cor'] = cor_encontrada

        if preco_informado <= 0 and preco_catalogo > 0:
            preco_informado = preco_catalogo
            origem_preco[id(item)] = 'catálogo'
        elif preco_informado <= 0:
            itens_sem_preco.append(item)
            origem_preco[id(item)] = 'pendente'

        item['preco_unitario'] = round(preco_informado, 2)
        item['preco'] = round(preco_informado, 2)
        item['subtotal'] = round(preco_informado * quantidade, 2)
        itens_atualizados.append(item)

    subtotal_catalogo = round(
        sum(
            float(item.get('subtotal') or 0)
            for item in itens_atualizados
            if origem_preco.get(id(item)) == 'catálogo'
        ),
        2,
    )
    subtotal_existente = round(
        sum(
            float(item.get('subtotal') or 0)
            for item in itens_atualizados
            if origem_preco.get(id(item)) not in {'pendente', 'catálogo'}
        ),
        2,
    )
    quantidade_pendente = sum(
        int(item.get('quantidade') or 0)
        for item in itens_sem_preco
    )

    residual = round(353.50 - subtotal_catalogo - subtotal_existente, 2)
    if quantidade_pendente > 0 and residual > 0:
        fallback_centavos = int(residual * 100)
        base_centavos, resto_centavos = divmod(fallback_centavos, quantidade_pendente)

        unidade_fallback = 0
        for item in itens_sem_preco:
            quantidade = int(item.get('quantidade') or 0)
            acrescimo = 1 if unidade_fallback < resto_centavos else 0
            preco_unitario = (base_centavos + acrescimo) / 100
            item['preco_unitario'] = round(preco_unitario, 2)
            item['preco'] = round(preco_unitario, 2)
            item['subtotal'] = round(preco_unitario * quantidade, 2)
            unidade_fallback += quantidade
            origem_preco[id(item)] = 'fallback R$ 353,50'

    elif quantidade_pendente > 0:
        for item in itens_sem_preco:
            item['preco_unitario'] = 0
            item['preco'] = 0
            item['subtotal'] = 0
            origem_preco[id(item)] = 'sem preço no catálogo'

    pedido.itens = json.dumps(itens_atualizados, ensure_ascii=False)

    subtotal_total = round(
        sum(float(item.get('subtotal') or 0) for item in itens_atualizados),
        2,
    )
    pedido.valor_total = subtotal_total
    pedido.data_atualizacao = datetime.utcnow()

    if carrinho:
        carrinho.itens = pedido.itens
        carrinho.valor_total = subtotal_total
        carrinho.data_atualizacao = datetime.utcnow()

    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Falha ao corrigir preços do pedido V-0884.')
        return '<h1>Falha ao corrigir os preços do pedido #V-0884</h1>', 500

    linhas = []
    itens_zero = []
    for item in itens_atualizados:
        preco = float(item.get('preco_unitario') or item.get('preco') or 0)
        subtotal = float(item.get('subtotal') or 0)
        origem = origem_preco.get(id(item), 'não alterado')
        linhas.append(
            '<li>'
            f"{item.get('quantidade') or 0}x {item.get('nome') or 'Produto'}"
            f" · REF {item.get('referencia') or item.get('codigo') or '-'}"
            f" · Cor {item.get('cor') or 'Não informado'}"
            f" · Tam. {item.get('tamanho') or 'Não informado'}"
            f" · R$ {preco:.2f}"
            f" · Subtotal R$ {subtotal:.2f}"
            f" · Origem: {origem}"
            '</li>'
        )
        if preco <= 0:
            itens_zero.append(item)

    frete_existente = float(pedido.frete_estimado or 0)
    return (
        '<h1>Preços corrigidos - Pedido #V-0884</h1>'
        f'<p>ID real: {pedido.id}</p>'
        '<ul>' + ''.join(linhas) + '</ul>'
        f'<p>Subtotal atualizado: R$ {subtotal_total:.2f}</p>'
        f'<p>Frete existente: R$ {frete_existente:.2f}</p>'
        f'<p>Total do pedido: R$ {subtotal_total + frete_existente:.2f}</p>'
        f'<p>Itens que permaneceram com R$ 0,00: {len(itens_zero)}</p>'
    ), 200


@main_bp.route('/admin/recuperar-v0884', methods=['GET', 'POST'])
@role_required('admin')
def admin_recuperar_pedido_v0884():
    carrinho = db.session.get(CarrinhoVisitante, 884)
    pedido = carrinho.pedido if carrinho and carrinho.pedido_id else None

    if pedido is None:
        pedido = Pedido.query.filter(Pedido.observacao.ilike('%V-0884%')).first()

    if pedido is None:
        pedido = Pedido.query.filter(
            or_(
                Pedido.nome_cliente.ilike('%Ana Carolina Oliveira Porto%'),
                Pedido.usuario.has(
                    or_(
                        Usuario.nome.ilike('%Ana Carolina Oliveira Porto%'),
                        Usuario.whatsapp.ilike('%33988128478%'),
                    )
                ),
            )
        ).order_by(Pedido.id.desc()).first()

    if pedido is None:
        pedido = db.session.get(Pedido, 884)

    if pedido is None:
        if request.method == 'GET':
            return '<h1>Pedido #V-0884 não encontrado no banco</h1>', 404
        return '<h1>Pedido #V-0884 não encontrado no banco</h1>', 404

    try:
        itens_atuais = json.loads(pedido.itens or '[]')
    except (TypeError, json.JSONDecodeError):
        itens_atuais = []

    quantidade_atual = sum(
        int(item.get('quantidade') or 0)
        for item in itens_atuais
        if isinstance(item, dict)
    ) if isinstance(itens_atuais, list) else 0

    if request.method == 'GET':
        return (
            '<h1>Pedido #V-0884 localizado</h1>'
            f'<p>ID real: {pedido.id}</p>'
            f'<p>Status atual: {pedido.status}</p>'
            f'<p>Quantidade de itens atual: {quantidade_atual}</p>'
            '<form method="post">'
            '<button type="submit">Reconstruir itens e restaurar no painel</button>'
            '</form>'
        ), 200

    try:
        usuario = pedido.usuario
        if usuario:
            usuario.nome = 'Ana Carolina Oliveira Porto'
            usuario.whatsapp = '33988128478'
        pedido.nome_cliente = 'Ana Carolina Oliveira Porto'

        itens_para_recuperar = [
            {'nome': 'Conjunto short saia e top', 'referencia': '473', 'tamanho': 'G'},
            {'nome': 'Conjunto short saia e top', 'referencia': '473', 'tamanho': 'M'},
            {'nome': 'Conjunto short saia e top', 'referencia': '473', 'tamanho': 'M'},
            {'nome': 'Conjunto short saia e top', 'referencia': '473', 'tamanho': 'M'},
            {'nome': 'Conjunto short saia e top', 'referencia': '473', 'tamanho': 'M'},
            {'nome': 'Conjunto short saia e top', 'referencia': '473', 'tamanho': 'G'},
            {'nome': 'Vestido esportivo', 'referencia': '467', 'tamanho': 'M'},
            {'nome': 'Calça Flare', 'referencia': '443', 'tamanho': 'G'},
            {'nome': 'Saia com short e bolso', 'referencia': '523', 'tamanho': 'M'},
            {'nome': 'Top alça lado só', 'referencia': '151', 'tamanho': 'M'},
            {'nome': 'Top alça lado só', 'referencia': '151', 'tamanho': 'M'},
            {'nome': 'Top alça lado só', 'referencia': '151', 'tamanho': 'G'},
            {'nome': 'Top', 'referencia': '429', 'tamanho': 'GG'},
            {'nome': 'Top ombro só com detalhe', 'referencia': '273', 'tamanho': 'G'},
        ]

        itens_recuperados = []
        avisos = []
        total_com_precos = 0
        precos_encontrados = 0

        for especificacao in itens_para_recuperar:
            produto = Produto.query.filter(
                db.func.lower(db.func.trim(Produto.codigo)) ==
                especificacao['referencia'].casefold()
            ).first()
            cor_encontrada = 'Não informado'
            tamanho_encontrado = None

            if produto:
                candidatos = []
                for variante in variantes_do_produto(produto):
                    tamanho = next(
                        (
                            grade for grade in variante.get('tamanhos', [])
                            if str(grade.get('nome') or '').strip().casefold()
                            == especificacao['tamanho'].casefold()
                        ),
                        None,
                    )
                    if tamanho:
                        candidatos.append((variante, tamanho))

                if len(candidatos) == 1:
                    variante, tamanho_encontrado = candidatos[0]
                    cor_encontrada = variante.get('cor') or 'Não informado'
                elif not candidatos:
                    tamanho_encontrado = next(
                        (
                            grade for grade in grade_do_produto(produto)
                            if str(grade.get('nome') or '').strip().casefold()
                            == especificacao['tamanho'].casefold()
                        ),
                        None,
                    )

                if tamanho_encontrado:
                    preco_base = tamanho_encontrado.get('preco') or preco_tamanho(
                        produto, especificacao['tamanho']
                    )
                    precos = precos_para_venda(produto, preco_base)
                    preco_item = float(precos.get('preco') or 0)
                    if preco_item > 0:
                        total_com_precos += preco_item
                        precos_encontrados += 1
                else:
                    precos = {'preco_original': 0, 'preco': 0}
                    avisos.append(
                        f"Variação não encontrada: REF {especificacao['referencia']} "
                        f"{especificacao['tamanho']}"
                    )
            else:
                precos = {'preco_original': 0, 'preco': 0}
                avisos.append(f"REF {especificacao['referencia']} não encontrada")

            itens_recuperados.append({
                'id': produto.id if produto else None,
                'nome': produto.nome if produto else especificacao['nome'],
                'cor': cor_encontrada,
                'tamanho': tamanho_encontrado.get('nome')
                if tamanho_encontrado
                else especificacao['tamanho'],
                'quantidade': 1,
                **precos,
                'referencia': produto.codigo if produto else especificacao['referencia'],
                'codigo': produto.codigo if produto else especificacao['referencia'],
                'imagem': produto.imagem_url if produto else '',
            })

        pedido.itens = json.dumps(itens_recuperados, ensure_ascii=False)
        pedido.valor_total = (
            round(total_com_precos, 2)
            if precos_encontrados == len(itens_recuperados)
            else 353.50
        )
        pedido.status = 'ABERTO'
        pedido.data_pagamento = None
        pedido.ultima_atividade_cliente_em = datetime.utcnow()
        pedido.data_atualizacao = datetime.utcnow()

        if carrinho:
            carrinho.nome_cliente = 'Ana Carolina Oliveira Porto'
            carrinho.whatsapp = '33988128478'
            carrinho.status = 'CONVERTIDO'
            carrinho.pedido_id = pedido.id
            carrinho.itens = pedido.itens
            carrinho.valor_total = pedido.valor_total
            carrinho.data_atualizacao = datetime.utcnow()

        db.session.commit()

        quantidade_final = sum(
            int(item.get('quantidade') or 0)
            for item in itens_recuperados
        )
        aviso_html = ''.join(f'<li>{aviso}</li>' for aviso in avisos)
        if aviso_html:
            aviso_html = '<p>Avisos:</p><ul>' + aviso_html + '</ul>'

        return (
            '<h1>Pedido #V-0884 restaurado</h1>'
            f'<p>ID real: {pedido.id}</p>'
            f'<p>Novo status: {pedido.status}</p>'
            f'<p>Total de itens: {quantidade_final}</p>'
            f'<p>Valor total: R$ {pedido.valor_total:.2f}</p>'
            f'{aviso_html}'
        ), 200
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Falha ao atualizar o pedido V-0884 existente.')
        return '<h1>Falha ao restaurar o pedido #V-0884</h1>', 500


@main_bp.route('/admin/recuperar-1382', methods=['GET', 'POST'])
@role_required('admin')
def admin_recuperar_pedido_1382():
    if request.method == 'GET':
        return (
            '<h1>Recuperar Pedido #1382</h1>'
            '<form method="post">'
            '<button type="submit">Confirmar recuperação</button>'
            '</form>'
        ), 200

    pedido = Pedido.query.get(1382)
    if not pedido:
        return jsonify({"sucesso": False, "mensagem": "Pedido não encontrado."}), 404
    if pedido.status not in {'CANCELADO', 'ABANDONADO'}:
        return jsonify({
            "sucesso": False,
            "mensagem": "O pedido precisa estar cancelado ou abandonado para ser recuperado.",
        }), 409

    try:
        if json.loads(pedido.itens or '[]'):
            return jsonify({
                "sucesso": False,
                "mensagem": "O pedido já possui itens; recuperação interrompida para evitar duplicidade.",
            }), 409

        itens_para_recuperar = [
            {"referencia": "467", "cor": "Caramelo", "tamanho": "G", "quantidade": 1},
            {"referencia": "467", "cor": "Caramelo", "tamanho": "M", "quantidade": 2},
            {"referencia": "467", "cor": "Verde militar", "tamanho": "G", "quantidade": 1},
            {"referencia": "467", "cor": "Verde militar", "tamanho": "M", "quantidade": 2},
            {"referencia": "467", "cor": "Açaí", "tamanho": "G", "quantidade": 1},
            {"referencia": "467", "cor": "Açaí", "tamanho": "M", "quantidade": 1},
            {"referencia": "467", "cor": "Grafite", "tamanho": "G", "quantidade": 1},
            {"referencia": "467", "cor": "Grafite", "tamanho": "M", "quantidade": 2},
            {"referencia": "467", "cor": "Telha", "tamanho": "G", "quantidade": 1},
            {"referencia": "467", "cor": "Telha", "tamanho": "M", "quantidade": 1},
            {"referencia": "066", "cor": "Roxo", "tamanho": "G", "quantidade": 2},
            {"referencia": "066", "cor": "Roxo", "tamanho": "M", "quantidade": 2},
            {"referencia": "066", "cor": "Verde militar", "tamanho": "G", "quantidade": 2},
            {"referencia": "066", "cor": "Verde militar", "tamanho": "M", "quantidade": 2},
            {"referencia": "066", "cor": "Telha", "tamanho": "G", "quantidade": 2},
            {"referencia": "066", "cor": "Telha", "tamanho": "M", "quantidade": 2},
            {"referencia": "066", "cor": "Azul marinho", "tamanho": "G", "quantidade": 2},
            {"referencia": "066", "cor": "Azul marinho", "tamanho": "M", "quantidade": 2},
            {"referencia": "387", "cor": "Verde água", "tamanho": "G", "quantidade": 2},
            {"referencia": "387", "cor": "Verde água", "tamanho": "M", "quantidade": 2},
            {"referencia": "387", "cor": "Azul marinho", "tamanho": "G", "quantidade": 2},
            {"referencia": "387", "cor": "Azul marinho", "tamanho": "M", "quantidade": 2},
            {"referencia": "387", "cor": "Fúcsia", "tamanho": "G", "quantidade": 2},
            {"referencia": "387", "cor": "Fúcsia", "tamanho": "M", "quantidade": 2},
            {"referencia": "0465", "cor": "Caramelo", "tamanho": "G", "quantidade": 2},
            {"referencia": "0465", "cor": "Caramelo", "tamanho": "M", "quantidade": 2},
            {"referencia": "0465", "cor": "Azul marinho", "tamanho": "G", "quantidade": 3},
            {"referencia": "0465", "cor": "Azul marinho", "tamanho": "M", "quantidade": 3},
            {"referencia": "0442", "cor": "Verde militar", "tamanho": "G", "quantidade": 3},
            {"referencia": "0442", "cor": "Verde militar", "tamanho": "M", "quantidade": 3},
            {"referencia": "0442", "cor": "Fúcsia", "tamanho": "G", "quantidade": 3},
            {"referencia": "0442", "cor": "Azul marinho", "tamanho": "G", "quantidade": 5},
            {"referencia": "0442", "cor": "Azul marinho", "tamanho": "M", "quantidade": 5},
            {"referencia": "0442", "cor": "Preto", "tamanho": "G", "quantidade": 5},
            {"referencia": "0442", "cor": "Preto", "tamanho": "M", "quantidade": 5},
            {"referencia": "523", "cor": "Grafite", "tamanho": "G", "quantidade": 2},
            {"referencia": "523", "cor": "Grafite", "tamanho": "M", "quantidade": 2},
            {"referencia": "523", "cor": "Açaí", "tamanho": "G", "quantidade": 2},
            {"referencia": "523", "cor": "Açaí", "tamanho": "M", "quantidade": 2},
            {"referencia": "531", "cor": "Preto", "tamanho": "GG2", "quantidade": 2},
            {"referencia": "531", "cor": "Preto", "tamanho": "GG1", "quantidade": 2},
            {"referencia": "531", "cor": "Verde militar", "tamanho": "GG2", "quantidade": 1},
            {"referencia": "531", "cor": "Verde militar", "tamanho": "GG1", "quantidade": 1},
            {"referencia": "531", "cor": "Azul marinho", "tamanho": "GG2", "quantidade": 1},
            {"referencia": "531", "cor": "Azul marinho", "tamanho": "GG1", "quantidade": 1},
            {"referencia": "484", "cor": "Cacau", "tamanho": "G", "quantidade": 2},
            {"referencia": "484", "cor": "Cacau", "tamanho": "M", "quantidade": 2},
            {"referencia": "484", "cor": "Azul marinho", "tamanho": "G", "quantidade": 2},
            {"referencia": "484", "cor": "Azul marinho", "tamanho": "M", "quantidade": 2},
            {"referencia": "515", "cor": "Roxo", "tamanho": "G", "quantidade": 1},
            {"referencia": "515", "cor": "Roxo", "tamanho": "M", "quantidade": 2},
            {"referencia": "515", "cor": "Azul marinho", "tamanho": "M", "quantidade": 1},
            {"referencia": "515", "cor": "Azul marinho", "tamanho": "G", "quantidade": 2},
            {"referencia": "508", "cor": "Açaí", "tamanho": "G", "quantidade": 2},
            {"referencia": "508", "cor": "Açaí", "tamanho": "M", "quantidade": 2},
            {"referencia": "508", "cor": "Rosa quente", "tamanho": "G", "quantidade": 2},
            {"referencia": "508", "cor": "Rosa quente", "tamanho": "M", "quantidade": 2},
            {"referencia": "504", "cor": "Telha", "tamanho": "G", "quantidade": 1},
            {"referencia": "504", "cor": "Telha", "tamanho": "M", "quantidade": 1},
            {"referencia": "504", "cor": "Grafite", "tamanho": "G", "quantidade": 2},
            {"referencia": "504", "cor": "Grafite", "tamanho": "M", "quantidade": 2},
            {"referencia": "504", "cor": "Açaí", "tamanho": "G", "quantidade": 2},
            {"referencia": "504", "cor": "Açaí", "tamanho": "M", "quantidade": 2},
            {"referencia": "382", "cor": "Azul bebê", "tamanho": "G", "quantidade": 2},
            {"referencia": "382", "cor": "Azul bebê", "tamanho": "M", "quantidade": 2},
            {"referencia": "382", "cor": "Terracota", "tamanho": "G", "quantidade": 2},
            {"referencia": "382", "cor": "Terracota", "tamanho": "M", "quantidade": 2},
            {"referencia": "382", "cor": "Rosa bebê", "tamanho": "G", "quantidade": 2},
            {"referencia": "382", "cor": "Rosa bebê", "tamanho": "M", "quantidade": 2},
            {"referencia": "382", "cor": "Verde militar", "tamanho": "G", "quantidade": 2},
            {"referencia": "382", "cor": "Verde militar", "tamanho": "M", "quantidade": 2},
            {"referencia": "459", "cor": "Telha", "tamanho": "G", "quantidade": 2},
            {"referencia": "459", "cor": "Telha", "tamanho": "M", "quantidade": 2},
            {"referencia": "459", "cor": "Verde militar", "tamanho": "G", "quantidade": 2},
            {"referencia": "487", "cor": "Azul marinho", "tamanho": "M", "quantidade": 1},
            {"referencia": "487", "cor": "Azul marinho", "tamanho": "G", "quantidade": 2},
            {"referencia": "487", "cor": "Vinho", "tamanho": "G", "quantidade": 2},
            {"referencia": "487", "cor": "Vinho", "tamanho": "M", "quantidade": 2},
            {"referencia": "306", "cor": "Grafite", "tamanho": "G", "quantidade": 2},
            {"referencia": "306", "cor": "Grafite", "tamanho": "M", "quantidade": 1},
            {"referencia": "306", "cor": "Caramelo", "tamanho": "G", "quantidade": 1},
            {"referencia": "306", "cor": "Caramelo", "tamanho": "M", "quantidade": 2},
            {"referencia": "306", "cor": "Roxo", "tamanho": "G", "quantidade": 2},
            {"referencia": "306", "cor": "Roxo", "tamanho": "M", "quantidade": 2},
            {"referencia": "342", "cor": "Cacau", "tamanho": "G", "quantidade": 1},
            {"referencia": "342", "cor": "Cacau", "tamanho": "M", "quantidade": 1},
            {"referencia": "342", "cor": "Verde musgo", "tamanho": "G", "quantidade": 2},
            {"referencia": "342", "cor": "Fúcsia", "tamanho": "G", "quantidade": 2},
            {"referencia": "342", "cor": "Fúcsia", "tamanho": "M", "quantidade": 2},
            {"referencia": "248", "cor": "Grafite", "tamanho": "G", "quantidade": 1},
            {"referencia": "248", "cor": "Telha", "tamanho": "M", "quantidade": 1},
            {"referencia": "248", "cor": "Telha", "tamanho": "G", "quantidade": 2},
            {"referencia": "304", "cor": "Azul marinho", "tamanho": "M", "quantidade": 3},
            {"referencia": "304", "cor": "Preto", "tamanho": "M", "quantidade": 3},
            {"referencia": "348", "cor": "Verde militar", "tamanho": "G", "quantidade": 2},
            {"referencia": "348", "cor": "Verde militar", "tamanho": "M", "quantidade": 2},
            {"referencia": "529", "cor": "Telha", "tamanho": "GG2", "quantidade": 2},
            {"referencia": "529", "cor": "Telha", "tamanho": "GG1", "quantidade": 2},
            {"referencia": "529", "cor": "Vinho", "tamanho": "GG1", "quantidade": 2},
            {"referencia": "367", "cor": "Vinho", "tamanho": "G", "quantidade": 2},
            {"referencia": "367", "cor": "Vinho", "tamanho": "M", "quantidade": 2},
            {"referencia": "530", "cor": "Bordô", "tamanho": "GG2", "quantidade": 2},
            {"referencia": "530", "cor": "Bordô", "tamanho": "GG1", "quantidade": 2},
            {"referencia": "463", "cor": "Caramelo", "tamanho": "G", "quantidade": 2},
            {"referencia": "463", "cor": "Caramelo", "tamanho": "M", "quantidade": 2},
            {"referencia": "0147", "cor": "Grafite", "tamanho": "G", "quantidade": 2},
            {"referencia": "0147", "cor": "Grafite", "tamanho": "M", "quantidade": 2},
            {"referencia": "0147", "cor": "Verde militar", "tamanho": "G", "quantidade": 2},
            {"referencia": "0147", "cor": "Verde militar", "tamanho": "M", "quantidade": 2},
            {"referencia": "502", "cor": "Telha", "tamanho": "G", "quantidade": 2},
            {"referencia": "502", "cor": "Telha", "tamanho": "M", "quantidade": 2},
            {"referencia": "502", "cor": "Grafite", "tamanho": "G", "quantidade": 2},
            {"referencia": "502", "cor": "Grafite", "tamanho": "M", "quantidade": 2},
            {"referencia": "471", "cor": "Caramelo", "tamanho": "G", "quantidade": 2},
            {"referencia": "471", "cor": "Caramelo", "tamanho": "M", "quantidade": 2},
            {"referencia": "453", "cor": "Açaí", "tamanho": "G", "quantidade": 2},
            {"referencia": "453", "cor": "Açaí", "tamanho": "M", "quantidade": 2},
            {"referencia": "453", "cor": "Azul marinho", "tamanho": "G", "quantidade": 2},
            {"referencia": "453", "cor": "Azul marinho", "tamanho": "M", "quantidade": 2},
            {"referencia": "333", "cor": "Verde musgo", "tamanho": "G", "quantidade": 1},
            {"referencia": "333", "cor": "Verde musgo", "tamanho": "M", "quantidade": 1},
            {"referencia": "333", "cor": "Açaí", "tamanho": "G", "quantidade": 2},
            {"referencia": "333", "cor": "Açaí", "tamanho": "M", "quantidade": 2},
            {"referencia": "333", "cor": "Vinho", "tamanho": "G", "quantidade": 1},
            {"referencia": "333", "cor": "Vinho", "tamanho": "M", "quantidade": 2},
            {"referencia": "002", "cor": "Rosé", "tamanho": "M", "quantidade": 1},
            {"referencia": "002", "cor": "Rosé", "tamanho": "G", "quantidade": 2},
            {"referencia": "002", "cor": "Terracota", "tamanho": "G", "quantidade": 2},
            {"referencia": "443", "cor": "Verde militar", "tamanho": "G", "quantidade": 2},
            {"referencia": "443", "cor": "Verde militar", "tamanho": "M", "quantidade": 2},
            {"referencia": "443", "cor": "Azul marinho", "tamanho": "G", "quantidade": 2},
            {"referencia": "443", "cor": "Azul marinho", "tamanho": "M", "quantidade": 2},
            {"referencia": "443", "cor": "Bordô", "tamanho": "M", "quantidade": 2},
            {"referencia": "347", "cor": "Marrom", "tamanho": "G", "quantidade": 1},
            {"referencia": "347", "cor": "Marrom", "tamanho": "M", "quantidade": 1},
            {"referencia": "347", "cor": "Verde militar", "tamanho": "G", "quantidade": 1},
            {"referencia": "347", "cor": "Verde militar", "tamanho": "M", "quantidade": 2},
            {"referencia": "347", "cor": "Marsala", "tamanho": "G", "quantidade": 1},
            {"referencia": "347", "cor": "Marsala", "tamanho": "M", "quantidade": 2},
            {"referencia": "347", "cor": "Azul marinho", "tamanho": "G", "quantidade": 2},
            {"referencia": "347", "cor": "Azul marinho", "tamanho": "M", "quantidade": 1},
            {"referencia": "330", "cor": "Grafite", "tamanho": "G", "quantidade": 1},
            {"referencia": "330", "cor": "Grafite", "tamanho": "M", "quantidade": 1},
            {"referencia": "330", "cor": "Caramelo", "tamanho": "G", "quantidade": 2},
            {"referencia": "330", "cor": "Caramelo", "tamanho": "M", "quantidade": 2},
            {"referencia": "330", "cor": "Roxo", "tamanho": "G", "quantidade": 2},
            {"referencia": "330", "cor": "Roxo", "tamanho": "M", "quantidade": 2},
            {"referencia": "330", "cor": "Verde militar", "tamanho": "G", "quantidade": 2},
            {"referencia": "330", "cor": "Verde militar", "tamanho": "M", "quantidade": 2},
            {"referencia": "521", "cor": "Caramelo", "tamanho": "G", "quantidade": 2},
            {"referencia": "521", "cor": "Caramelo", "tamanho": "M", "quantidade": 2},
            {"referencia": "521", "cor": "Lilás", "tamanho": "M", "quantidade": 1},
            {"referencia": "521", "cor": "Lilás", "tamanho": "G", "quantidade": 2},
            {"referencia": "521", "cor": "Telha", "tamanho": "M", "quantidade": 1},
            {"referencia": "520", "cor": "Fúcsia", "tamanho": "G", "quantidade": 2},
            {"referencia": "520", "cor": "Açaí", "tamanho": "M", "quantidade": 3},
        ]

        itens_recuperados = []
        estoques_por_variacao = {}
        for item in itens_para_recuperar:
            produto = Produto.query.filter_by(codigo=item['referencia']).first()
            if not produto:
                raise ValueError(f"Produto com REF {item['referencia']} não encontrado.")

            variante = next(
                (
                    variacao for variacao in variantes_do_produto(produto)
                    if chave_cor(variacao.get('cor')) == chave_cor(item['cor'])
                ),
                None,
            )
            tamanho = next(
                (
                    grade for grade in (variante or {}).get('tamanhos', [])
                    if grade.get('nome', '').casefold() == item['tamanho'].casefold()
                ),
                None,
            )
            if not tamanho:
                raise ValueError(
                    f"Variação não encontrada: REF {item['referencia']}, "
                    f"{item['cor']} {item['tamanho']}."
                )

            precos = precos_para_venda(produto, tamanho.get('preco') or produto.preco)
            chave = (produto.id, chave_cor(item['cor']), tamanho['nome'].casefold())
            if chave not in estoques_por_variacao:
                estoques_por_variacao[chave] = {
                    "produto": produto,
                    "cor": item['cor'],
                    "tamanho": tamanho['nome'],
                    "quantidade": 0,
                    "estoque": int(tamanho.get('estoque') or 0),
                }
            estoques_por_variacao[chave]["quantidade"] += item['quantidade']
            itens_recuperados.append({
                "id": produto.id,
                "nome": produto.nome,
                "cor": item['cor'],
                "tamanho": tamanho['nome'],
                "quantidade": item['quantidade'],
                **precos,
                "referencia": produto.codigo or item['referencia'],
                "codigo": produto.codigo or item['referencia'],
                "imagem": produto.imagem_url,
            })

        for saida in estoques_por_variacao.values():
            if saida['quantidade'] > saida['estoque']:
                raise ValueError(
                    f"Estoque insuficiente para REF {saida['produto'].codigo}, "
                    f"{saida['cor']} {saida['tamanho']}: disponível "
                    f"{saida['estoque']}, solicitado {saida['quantidade']}."
                )

        for saida in estoques_por_variacao.values():
            resultado = atualizar_estoque_variante(
                saida['produto'],
                saida['cor'],
                saida['tamanho'],
                -saida['quantidade'],
                origem='AJUSTE_ADMIN',
                motivo='Recuperação do pedido 1382',
                pedido_id=pedido.id,
                usuario_id=pedido.usuario_id,
            )
            if resultado is None:
                raise ValueError(
                    f"Não foi possível atualizar o estoque da REF "
                    f"{saida['produto'].codigo}."
                )

        pedido.itens = json.dumps(itens_recuperados, ensure_ascii=False)
        recalcular_total_pedido(pedido)
        pedido.status = 'PAGO'
        pedido.data_pagamento = datetime.utcnow()
        pedido.data_atualizacao = pedido.data_pagamento
        db.session.commit()
        return (
            '<h1>Sucesso!</h1>'
            '<p>O Pedido #1382 foi recuperado, o estoque atualizado e o valor total recalculado.</p>'
        ), 200
    except (TypeError, ValueError, json.JSONDecodeError) as erro:
        db.session.rollback()
        return jsonify({"sucesso": False, "mensagem": str(erro)}), 409
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Falha ao recuperar o pedido 1382.')
        return jsonify({
            "sucesso": False,
            "mensagem": "Não foi possível recuperar o pedido.",
        }), 500


@main_bp.route('/api/admin/pedidos/excluir', methods=['POST'])
@role_required('admin', 'vendedora')
def api_admin_excluir_pedido():
    if not session.get('admin_logado'):
        return jsonify({"sucesso": False, "mensagem": "Não autorizado."}), 403
    dados = request.get_json(silent=True) or {}
    pedido = db.session.get(Pedido, dados.get('id'))
    if not pedido:
        return jsonify({"sucesso": False, "mensagem": "Pedido não encontrado."}), 404
    if pedido.status != 'CONCLUIDO':
        return jsonify({"sucesso": False, "mensagem": "Somente pedidos concluídos podem ser excluídos."}), 409

    try:
        db.session.delete(pedido)
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Falha ao excluir pedido concluído %s.', pedido.id)
        return jsonify({"sucesso": False, "mensagem": "Não foi possível excluir o pedido."}), 500

    return jsonify({"sucesso": True, "mensagem": "Pedido concluído excluído."})

@main_bp.route('/api/admin/produtos', methods=['GET'])
@role_required('admin', 'vendedora')
def api_admin_produtos():
    if not session.get('admin_logado'): return jsonify([])
    produtos = Produto.query.options(selectinload(Produto.imagens)).all()
    return jsonify([{
        "id": p.id, "codigo": p.codigo, "nome": p.nome, "categoria": categoria_para_exibicao(p), "categoria_manual": bool(p.categoria), "preco": p.preco,
        "precos": {tamanho: preco_tamanho(p, tamanho) for tamanho in ('P', 'M', 'G', 'GG')}, "grade": grade_do_produto(p), "cores": p.cores_config, "variantes": variantes_com_cor_hex(variantes_do_produto(p)), "imagem_url": p.imagem_url,
        "imagens": [{"id": imagem.id, "url": imagem.imagem_url} for imagem in p.imagens],
        "promocao": p.promocao, "desconto_ativo": p.desconto_ativo,
        "desconto_tipo": p.desconto_tipo if p.desconto_ativo else None,
        "desconto_valor": p.desconto_valor if p.desconto_ativo else None,
        "preco_minimo": p.preco_minimo,
        "preco_minimo_original": p.preco_minimo_original,
        "ativo": p.ativo,
        "comprimento_cm": p.comprimento_cm, "largura_cm": p.largura_cm,
        "altura_cm": p.altura_cm, "peso_gramas": p.peso_gramas,
        "p": p.estoque_p, "m": p.estoque_m, "g": p.estoque_g, "gg": p.estoque_gg
    } for p in produtos])


@main_bp.route('/api/admin/produtos/desconto', methods=['POST'])
@role_required('admin')
def api_admin_definir_desconto_produtos():
    dados = request.get_json(silent=True) or {}
    produto_ids = dados.get('produto_ids')
    if (
        not isinstance(produto_ids, list)
        or not produto_ids
        or len(produto_ids) > 500
        or any(isinstance(produto_id, bool) or not isinstance(produto_id, int) or produto_id <= 0 for produto_id in produto_ids)
    ):
        return jsonify({"sucesso": False, "mensagem": "Selecione produtos válidos para atualizar."}), 400

    produto_ids = list(dict.fromkeys(produto_ids))
    produtos = Produto.query.filter(Produto.id.in_(produto_ids)).all()
    if len(produtos) != len(produto_ids):
        return jsonify({"sucesso": False, "mensagem": "Um ou mais produtos não foram encontrados."}), 404

    remover = dados.get('remover', False)
    if not isinstance(remover, bool):
        return jsonify({"sucesso": False, "mensagem": "A opção de remoção é inválida."}), 400

    if remover:
        produtos_alterados = [
            produto for produto in produtos
            if produto.desconto_tipo is not None or produto.desconto_valor is not None
        ]
        for produto in produtos_alterados:
            produto.desconto_tipo = None
            produto.desconto_valor = None
    else:
        tipo = dados.get('tipo')
        if not isinstance(tipo, str) or tipo not in {'percentual', 'valor'}:
            return jsonify({"sucesso": False, "mensagem": "Escolha desconto por percentual ou valor fixo."}), 400
        try:
            valor = Decimal(str(dados.get('valor')))
            if not valor.is_finite():
                return jsonify({"sucesso": False, "mensagem": "Informe um valor de desconto válido."}), 400
            valor_centavos = valor.quantize(Decimal('0.01'))
        except (InvalidOperation, TypeError, ValueError):
            return jsonify({"sucesso": False, "mensagem": "Informe um valor de desconto válido."}), 400
        if valor != valor_centavos or valor <= 0:
            return jsonify({"sucesso": False, "mensagem": "O desconto deve ser maior que zero e ter até duas casas decimais."}), 400
        if tipo == 'percentual' and valor >= 100:
            return jsonify({"sucesso": False, "mensagem": "O desconto percentual deve ser menor que 100%."}), 400

        for produto in produtos:
            precos_base = [
                float(tamanho.get('preco') or produto.preco or 0)
                for variante in variantes_do_produto(produto)
                for tamanho in variante.get('tamanhos', [])
            ]
            precos_validos = [preco for preco in precos_base if preco > 0]
            if not precos_validos:
                return jsonify({"sucesso": False, "mensagem": f"O produto {produto.codigo or produto.nome} não tem preço válido para receber desconto."}), 400
            if tipo == 'valor' and valor >= Decimal(str(produto.preco_minimo_original)):
                return jsonify({"sucesso": False, "mensagem": f"O desconto fixo deve ser menor que o menor preço do produto {produto.codigo or produto.nome}."}), 400
            if any(preco_final_com_desconto(preco, tipo, valor) <= 0 for preco in precos_validos):
                return jsonify({"sucesso": False, "mensagem": f"O desconto deixaria uma variação do produto {produto.codigo or produto.nome} sem preço."}), 400

        produtos_alterados = [
            produto for produto in produtos
            if produto.desconto_tipo != tipo
            or not produto.desconto_ativo
            or Decimal(str(produto.desconto_valor)) != valor
        ]
        for produto in produtos_alterados:
            produto.desconto_tipo = tipo
            produto.desconto_valor = float(valor)

    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('Falha ao atualizar descontos dos produtos.')
        return jsonify({"sucesso": False, "mensagem": "Não foi possível salvar os descontos."}), 500

    return jsonify({
        "sucesso": True,
        "quantidade": len(produtos_alterados),
        "mensagem": f"Desconto atualizado em {len(produtos_alterados)} produto(s)." if not remover else f"Desconto removido de {len(produtos_alterados)} produto(s).",
    })


@main_bp.route('/api/admin/produtos/<int:produto_id>/promocao', methods=['POST'])
def api_admin_definir_promocao(produto_id):
    if not session.get('admin_logado'):
        return jsonify({"sucesso": False, "mensagem": "Não autorizado."}), 403
    produto = db.session.get(Produto, produto_id)
    if not produto:
        return jsonify({"sucesso": False, "mensagem": "Produto não encontrado."}), 404
    dados = request.get_json(silent=True) or {}
    promocao = dados.get('promocao')
    if not isinstance(promocao, bool):
        return jsonify({"sucesso": False, "mensagem": "Seleção de promoção inválida."}), 400
    produto.promocao = promocao
    db.session.commit()
    return jsonify({"sucesso": True, "promocao": produto.promocao})

@main_bp.route('/api/admin/produtos/<int:produto_id>/ativo', methods=['POST'])
def api_admin_definir_ativo_produto(produto_id):
    if not session.get('admin_logado'):
        return jsonify({"sucesso": False, "mensagem": "Não autorizado."}), 403
    produto = db.session.get(Produto, produto_id)
    if not produto:
        return jsonify({"sucesso": False, "mensagem": "Produto não encontrado."}), 404
    ativo = (request.get_json(silent=True) or {}).get('ativo')
    if not isinstance(ativo, bool):
        return jsonify({"sucesso": False, "mensagem": "Estado do produto inválido."}), 400
    produto.ativo = ativo
    db.session.commit()
    return jsonify({"sucesso": True, "ativo": produto.ativo})


@main_bp.route('/api/admin/produtos/zerados/ativo', methods=['POST'])
@role_required('admin')
def api_admin_alterar_ativo_produtos_zerados():
    ativo = (request.get_json(silent=True) or {}).get('ativo')
    if not isinstance(ativo, bool):
        return jsonify({"sucesso": False, "mensagem": "Estado do produto inválido."}), 400

    produtos_zerados = [
        produto for produto in Produto.query.all()
        if estoque_total_produto(produto) == 0
    ]
    produtos_alterados = [produto for produto in produtos_zerados if produto.ativo != ativo]
    for produto in produtos_alterados:
        produto.ativo = ativo

    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('Falha ao atualizar em lote os produtos com estoque zerado.')
        return jsonify({"sucesso": False, "mensagem": "Não foi possível atualizar os produtos sem estoque."}), 500

    return jsonify({
        "sucesso": True,
        "ativo": ativo,
        "quantidade": len(produtos_alterados),
        "mensagem": f"{len(produtos_alterados)} produto(s) {'ativado(s)' if ativo else 'inativado(s)'}."
    })


@main_bp.route('/api/admin/importar-estoque', methods=['POST'])
def api_admin_importar_estoque():
    if not session.get('admin_logado'):
        return jsonify({"sucesso": False, "mensagem": "Não autorizado."}), 401

    arquivo = request.files.get('arquivo') or request.files.get('file') or request.files.get('txt')
    if arquivo is None or not getattr(arquivo, 'filename', None):
        return jsonify({"sucesso": False, "mensagem": "Selecione um arquivo .txt para importar."}), 400

    try:
        from scripts.importar_estoque import executar_importacao
        resultado = executar_importacao(
            app=current_app._get_current_object(),
            aplicar=True,
            arquivo=arquivo,
            gerar_referencia_ausente=True,
        )
    except Exception as erro:
        return jsonify({"sucesso": False, "mensagem": f"Erro ao importar estoque: {erro}"}), 500

    if not resultado.get('sucesso'):
        return jsonify({
            "sucesso": False,
            "mensagem": resultado.get('mensagem', 'Não foi possível importar o estoque.'),
            "problemas": resultado.get('problemas', []),
        }), 400

    return jsonify({
        "sucesso": True,
        "mensagem": resultado.get('mensagem', 'Importação concluída.'),
        "produtos": resultado.get('produtos', 0),
        "importada": resultado.get('importada', True),
    })

@main_bp.route('/api/admin/imagens-site')
def api_admin_imagens_site():
    if not session.get('admin_logado'):
        return jsonify([])
    garantir_imagens_site()
    return jsonify([{'chave': imagem.chave, 'nome': imagem.nome, 'imagem_url': imagem.imagem_url} for imagem in ImagemSite.query.order_by(ImagemSite.id).all()])

@main_bp.route('/api/admin/imagens-site/<chave>', methods=['POST'])
def api_admin_atualizar_imagem_site(chave):
    if not session.get('admin_logado'):
        return jsonify({'sucesso': False, 'mensagem': 'Não autorizado.'}), 401
    imagem = ImagemSite.query.filter_by(chave=chave).first()
    arquivo = request.files.get('imagem')
    if not imagem or not arquivo or not arquivo.filename:
        return jsonify({'sucesso': False, 'mensagem': 'Selecione uma imagem.'})
    try:
        imagem.imagem_url = salvar_arquivo_imagem(arquivo)
        db.session.commit()
        return jsonify({'sucesso': True, 'imagem_url': imagem.imagem_url})
    except (ValueError, OSError) as erro:
        db.session.rollback()
        return jsonify({'sucesso': False, 'mensagem': str(erro)})

@main_bp.route('/api/admin/produtos/atualizar', methods=['POST'])
def api_admin_atualizar_estoque():
    if not session.get('admin_logado'):
        return jsonify({"sucesso": False, "mensagem": "Não autorizado."}), 403
    dados = request.get_json(silent=True) or {}
    prod = Produto.query.get(dados.get('id'))
    if not prod:
        return jsonify({"sucesso": False, "mensagem": "Produto não encontrado."}), 404

    try:
        tamanhos = ('p', 'm', 'g', 'gg')
        for tamanho in tamanhos:
            if tamanho not in dados:
                continue
            valor_atual = getattr(prod, f'estoque_{tamanho}', 0) or 0
            valor_novo = int(dados[tamanho])
            if valor_novo < 0:
                return jsonify({"sucesso": False, "mensagem": "O estoque não pode ser negativo."}), 400
            if valor_novo != valor_atual:
                delta = valor_novo - valor_atual
                setattr(prod, f'estoque_{tamanho}', valor_novo)
                registrar_movimento_estoque(
                    prod,
                    cor='GERAL',
                    nome_tamanho=tamanho.upper(),
                    delta=delta,
                    origem='AJUSTE_ADMIN',
                    motivo='Ajuste manual do administrador',
                    usuario_id=current_user.id if current_user.is_authenticated else None,
                    estoque_anterior=valor_atual,
                    estoque_novo=valor_novo,
                )
        db.session.commit()
    except (TypeError, ValueError):
        db.session.rollback()
        return jsonify({"sucesso": False, "mensagem": "Informe quantidades válidas para o estoque."}), 400
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Falha ao ajustar estoque do produto %s.', prod.id)
        return jsonify({"sucesso": False, "mensagem": "Não foi possível atualizar o estoque."}), 500
    return jsonify({"sucesso": True})


@main_bp.route('/api/admin/produtos/<int:produto_id>/estoque/historico')
@role_required('admin')
def api_admin_historico_estoque_variacao(produto_id):
    produto = db.session.get(Produto, produto_id)
    if not produto:
        return jsonify({"sucesso": False, "mensagem": "Produto não encontrado."}), 404
    cor = request.args.get('cor', '').strip()
    tamanho = request.args.get('tamanho', '').strip()
    if not cor or not tamanho:
        return jsonify({"sucesso": False, "mensagem": "Informe a cor e o tamanho da variação."}), 400

    movimentos = (
        EstoqueMovimento.query
        .filter_by(produto_id=produto.id)
        .filter(db.func.lower(EstoqueMovimento.cor) == cor.casefold())
        .filter(db.func.lower(EstoqueMovimento.tamanho) == tamanho.casefold())
        .order_by(EstoqueMovimento.data_criacao.desc(), EstoqueMovimento.id.desc())
        .all()
    )
    return jsonify({
        "sucesso": True,
        "produto": produto.nome,
        "cor": cor,
        "tamanho": tamanho,
        "historico": [
            {
                "descricao": movimento.descricao or movimento.motivo or (
                    f"{'FOI REMOVIDO' if movimento.tipo == 'SAIDA' else 'FOI ADICIONADO'} "
                    f"{movimento.quantidade} REFERENTE AO PEDIDO DE ID: {movimento.pedido_id}"
                    if movimento.pedido_id is not None
                    else f"Movimentação de estoque: {movimento.tipo.lower()} {movimento.quantidade}"
                ),
                "usuario": movimento.usuario or (
                    "PEDIDO" if movimento.origem == 'PEDIDO'
                    else movimento.usuario_rel.nome if movimento.usuario_rel
                    else "Registro anterior"
                ),
                "estoque_anterior": movimento.estoque_anterior,
                "qtde_alterada": movimento.qtde_alterada if movimento.qtde_alterada is not None else (
                    -movimento.quantidade if movimento.tipo == 'SAIDA' else movimento.quantidade
                ),
                "estoque_novo": movimento.estoque_novo,
                "data_criacao": (
                    movimento.data_criacao or movimento.data_movimento
                ).strftime('%d/%m/%Y %H:%M:%S'),
            }
            for movimento in movimentos
        ],
    })

@main_bp.route('/api/admin/estoque/historico')
def api_admin_estoque_historico():
    if not session.get('admin_logado'):
        return jsonify([])
    movimentos = EstoqueMovimento.query.order_by(EstoqueMovimento.data_movimento.desc(), EstoqueMovimento.id.desc()).limit(200).all()
    return jsonify([
        {
            'id': movimento.id,
            'produto_id': movimento.produto_id,
            'produto': movimento.produto.nome if movimento.produto else 'Produto removido',
            'cor': movimento.cor,
            'tamanho': movimento.tamanho,
            'quantidade': movimento.quantidade,
            'tipo': movimento.tipo,
            'origem': movimento.origem,
            'motivo': movimento.motivo or '',
            'descricao': movimento.descricao or movimento.motivo or '',
            'usuario': movimento.usuario or (
                'PEDIDO' if movimento.origem == 'PEDIDO'
                else movimento.usuario_rel.nome if movimento.usuario_rel
                else 'Registro anterior'
            ),
            'estoque_anterior': movimento.estoque_anterior,
            'qtde_alterada': movimento.qtde_alterada if movimento.qtde_alterada is not None else (
                -movimento.quantidade if movimento.tipo == 'SAIDA' else movimento.quantidade
            ),
            'estoque_novo': movimento.estoque_novo,
            'data_criacao': (
                movimento.data_criacao or movimento.data_movimento
            ).strftime('%d/%m/%Y %H:%M:%S'),
            'data_movimento': movimento.data_movimento.strftime('%d/%m/%Y %H:%M:%S') if movimento.data_movimento else '',
        }
        for movimento in movimentos
    ])

@main_bp.route('/api/admin/produtos/cadastrar', methods=['POST'])
def api_admin_cadastrar_produto():
    if not session.get('admin_logado'): return jsonify({"sucesso": False})
    try:
        codigo = request.form.get('codigo', '').strip()
        nome = request.form.get('nome', '').strip()
        if referencia_em_uso(codigo):
            return jsonify({"sucesso": False, "mensagem": f"A referência {codigo} já está cadastrada."}), 409
        arquivos = [arquivo for arquivo in request.files.getlist('imagens') if arquivo and arquivo.filename]
        precos = ler_precos_formulario(request.form)
        try:
            grade_personalizada = json.loads(request.form.get('grade', '[]'))
        except json.JSONDecodeError:
            grade_personalizada = []
        try:
            cores_personalizadas = json.loads(request.form.get('cores', '[]'))
        except json.JSONDecodeError:
            cores_personalizadas = []
        try:
            variantes_personalizadas = json.loads(request.form.get('variantes', '[]'))
        except json.JSONDecodeError:
            variantes_personalizadas = []
        preco_unico = request.form.get('preco')
        quantidades = [int(request.form.get(tamanho) or 0) for tamanho in ('p', 'm', 'g', 'gg')]
        if not codigo or not nome or not arquivos or not variantes_personalizadas:
            return jsonify({"sucesso": False, "mensagem": "Código, nome e pelo menos uma foto são obrigatórios."})
        categoria = categoria_selecionada(request.form.get('categoria'), nome)
        tamanhos_personalizados = [tamanho for variante in variantes_personalizadas for tamanho in variante.get('tamanhos', [])]
        precos_grade = [float(tamanho.get('preco')) for tamanho in tamanhos_personalizados if tamanho.get('preco') not in (None, '')]
        if not preco_unico and (not tamanhos_personalizados or len(precos_grade) != len(tamanhos_personalizados)):
            return jsonify({"sucesso": False, "mensagem": "Informe um preço único ou o preço de cada tamanho."})
        preco_base = float(preco_unico or precos_grade[0])
        if preco_unico:
            precos = {'p': None, 'm': None, 'g': None, 'gg': None}
        variantes_normalizadas = []
        for variante in variantes_personalizadas:
            cor = normalizar_cor(variante.get('cor'))
            tamanhos = [{'nome': str(t.get('nome', '')).strip(), 'estoque': max(0, int(t.get('estoque', 0))), 'preco': float(t.get('preco') or preco_base)} for t in variante.get('tamanhos', []) if str(t.get('nome', '')).strip()]
            if tamanhos and cor:
                variantes_normalizadas.append({'cor': cor, 'tamanhos': tamanhos})
        if not variantes_normalizadas:
            return jsonify({"sucesso": False, "mensagem": "Adicione pelo menos uma cor e um tamanho válido."})
        cores_normalizadas = [cor for cor in (normalizar_cor(item) for item in cores_personalizadas) if cor]
        grade_normalizada = variantes_normalizadas[0]['tamanhos']
        medidas = ler_medidas_produto(request.form)
        novo_produto = Produto(codigo=codigo, nome=nome, categoria=categoria, preco=preco_base, preco_p=precos['p'], preco_m=precos['m'], preco_g=precos['g'], preco_gg=precos['gg'], grade=json.dumps(grade_normalizada, ensure_ascii=False), cores=json.dumps(cores_normalizadas), variantes=json.dumps(variantes_normalizadas, ensure_ascii=False), etiqueta='NOVO', imagem_url='img/default.jpg', estoque_p=quantidades[0], estoque_m=quantidades[1], estoque_g=quantidades[2], estoque_gg=quantidades[3], **medidas)
        db.session.add(novo_produto)
        salvar_imagens_produto(novo_produto, arquivos)
        db.session.commit()
        return jsonify({"sucesso": True})
    except ValueError as erro:
        db.session.rollback()
        return jsonify({"sucesso": False, "mensagem": str(erro)}), 400
    except IntegrityError:
        db.session.rollback()
        return jsonify({"sucesso": False, "mensagem": "Esta referência já foi cadastrada. Atualize a lista de estoque."}), 409
    except Exception as e:
        db.session.rollback()
        return jsonify({"sucesso": False, "mensagem": str(e)})

@main_bp.route('/api/admin/produtos/editar/<int:id>', methods=['POST'])
def api_admin_editar_produto(id):
    if not session.get('admin_logado'): return jsonify({"sucesso": False})
    try:
        prod = Produto.query.get(id)
        if not prod: return jsonify({"sucesso": False, "mensagem": "Produto não encontrado."})
        variantes_anteriores = variantes_do_produto(prod)
        estoques_legados_anteriores = {
            tamanho: int(getattr(prod, f'estoque_{tamanho}', 0) or 0)
            for tamanho in ('p', 'm', 'g', 'gg')
        }

        medidas = ler_medidas_produto(request.form)
        for campo, valor in medidas.items():
            if campo in request.form:
                setattr(prod, campo, valor)

        preco_base_anterior = float(prod.preco or 0)
        codigo_novo = request.form.get('codigo', prod.codigo).strip()
        if referencia_em_uso(codigo_novo, ignorar_id=prod.id):
            return jsonify({"sucesso": False, "mensagem": f"A referência {codigo_novo} já está cadastrada em outro produto."}), 409
        prod.codigo = codigo_novo
        prod.nome = request.form.get('nome', prod.nome)
        categoria_enviada = request.form.get('categoria')
        if categoria_enviada is not None:
            prod.categoria = categoria_selecionada(categoria_enviada, prod.nome)
        if request.form.get('preco'):
            prod.preco = float(request.form.get('preco'))
        precos = ler_precos_formulario(request.form)
        for tamanho, valor in precos.items():
            setattr(prod, f'preco_{tamanho}', valor)
        if request.form.get('grade'):
            prod.grade = request.form.get('grade')
        if request.form.get('cores') is not None:
            cores_editadas = [cor for cor in (normalizar_cor(item) for item in json.loads(request.form.get('cores', '[]'))) if cor]
            prod.cores = json.dumps(cores_editadas, ensure_ascii=False)
        if request.form.get('variantes'):
            variantes_editadas = json.loads(request.form.get('variantes'))
            variantes_editadas = [
                {
                    'cor': cor,
                    'tamanhos': [
                        {
                            **tamanho,
                            'preco': (
                                float(prod.preco)
                                if tamanho.get('preco') in (None, '') or float(tamanho['preco']) == preco_base_anterior
                                else float(tamanho['preco'])
                            ),
                        }
                        for tamanho in variante.get('tamanhos', [])
                    ],
                }
                for variante in variantes_editadas
                if (cor := normalizar_cor(variante.get('cor')))
            ]
            prod.variantes = json.dumps(variantes_editadas, ensure_ascii=False)
            prod.grade = json.dumps(variantes_editadas[0].get('tamanhos', []) if variantes_editadas else [], ensure_ascii=False)
            registrar_alteracoes_estoque_variantes(prod, variantes_anteriores, variantes_editadas)

        capa = request.files.get('capa')
        if capa and capa.filename:
            prod.imagem_url = salvar_arquivo_imagem(capa)
            
        salvar_imagens_produto(prod, request.files.getlist('imagens'))

        for tamanho, anterior in estoques_legados_anteriores.items():
            campo = f'estoque_{tamanho}'
            valor_novo = int(request.form.get(tamanho, anterior))
            setattr(prod, campo, valor_novo)
            if valor_novo != anterior:
                registrar_movimento_estoque(
                    prod,
                    cor='GERAL',
                    nome_tamanho=tamanho.upper(),
                    delta=valor_novo - anterior,
                    origem='AJUSTE_ADMIN',
                    motivo='Ajuste manual do administrador',
                    estoque_anterior=anterior,
                    estoque_novo=valor_novo,
                )

        if request.form.get('aplicar_medidas_a_todos') == 'true':
            for produto in Produto.query.all():
                for campo in medidas:
                    setattr(produto, campo, getattr(prod, campo))

        db.session.commit()
        return jsonify({"sucesso": True})
    except ValueError as erro:
        db.session.rollback()
        return jsonify({"sucesso": False, "mensagem": str(erro)}), 400
    except IntegrityError:
        db.session.rollback()
        return jsonify({"sucesso": False, "mensagem": "Esta referência já está cadastrada em outro produto."}), 409
    except Exception as e:
        db.session.rollback()
        return jsonify({"sucesso": False, "mensagem": str(e)})

@main_bp.route('/api/admin/produtos/<int:produto_id>/imagens/<int:imagem_id>/excluir', methods=['POST'])
def api_admin_excluir_imagem_produto(produto_id, imagem_id):
    if not session.get('admin_logado'):
        return jsonify({"sucesso": False, "mensagem": "Não autorizado."}), 401
    produto = Produto.query.get(produto_id)
    if not produto:
        return jsonify({"sucesso": False, "mensagem": "Produto não encontrado."}), 404
    imagem = ProdutoImagem.query.filter_by(id=imagem_id, produto_id=produto_id).first()
    if not imagem:
        return jsonify({"sucesso": False, "mensagem": "Imagem não encontrada."}), 404

    if produto.imagem_url == imagem.imagem_url:
        restantes = [item for item in produto.imagens if item.id != imagem_id]
        produto.imagem_url = restantes[0].imagem_url if restantes else 'img/default.jpg'

    db.session.delete(imagem)
    db.session.commit()
    return jsonify({"sucesso": True, "imagem_url": produto.imagem_url})


@main_bp.route('/api/admin/produtos/excluir/<int:id>', methods=['POST'])
def api_admin_excluir_produto(id):
    if not session.get('admin_logado'): return jsonify({"sucesso": False})
    try:
        prod = Produto.query.get(id)
        if prod:
            db.session.delete(prod)
            db.session.commit()
        return jsonify({"sucesso": True})
    except Exception as e:
        db.session.rollback()
        return jsonify({"sucesso": False, "mensagem": str(e)})

@main_bp.route('/api/admin/dashboard')
@role_required('admin')
def api_admin_dashboard():
    try:
        return _carregar_dados_dashboard_admin()
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            'Falha ao carregar o dashboard administrativo (inicio=%r, fim=%r, periodo=%r).',
            request.args.get('inicio'),
            request.args.get('fim'),
            request.args.get('periodo'),
        )
        return jsonify({
            "sucesso": False,
            "mensagem": "Não foi possível carregar as métricas do dashboard.",
        }), 500


def _carregar_dados_dashboard_admin():
    inicio, fim_exclusivo, erro_periodo = limites_periodo_requisicao()
    if erro_periodo:
        return jsonify({"sucesso": False, "mensagem": erro_periodo}), 400
    limpar_carrinhos_abandonados()

    chave_cache = ('dashboard', inicio, fim_exclusivo)
    dados_cache = _get_admin_panel_cache(chave_cache)
    if dados_cache is not None:
        resposta = jsonify(dados_cache)
        resposta.headers['Cache-Control'] = 'private, no-store'
        return resposta

    referencia_pagamento = db.func.coalesce(
        Pedido.data_pagamento,
        Pedido.data_atualizacao,
    )
    condicoes_periodo_pagamento = []
    condicoes_periodo_abertos = []
    condicoes_periodo_abandono = []
    if inicio is not None:
        condicoes_periodo_pagamento.append(referencia_pagamento >= inicio)
        condicoes_periodo_abertos.append(Pedido.data_atualizacao >= inicio)
        condicoes_periodo_abandono.append(Pedido.data_atualizacao >= inicio)
    if fim_exclusivo is not None:
        condicoes_periodo_pagamento.append(referencia_pagamento < fim_exclusivo)
        condicoes_periodo_abertos.append(Pedido.data_atualizacao < fim_exclusivo)
        condicoes_periodo_abandono.append(Pedido.data_atualizacao < fim_exclusivo)

    filtro_pagamentos = and_(
        Pedido.status.in_(STATUS_PEDIDOS_PAGOS),
        *condicoes_periodo_pagamento,
    )
    filtro_abertos = Pedido.status.in_(('ABERTO', 'PAGAMENTO'))
    filtro_abertos_periodo = and_(filtro_abertos, *condicoes_periodo_abertos)
    filtro_abandonos = and_(
        Pedido.status == 'ABANDONADO',
        *condicoes_periodo_abandono,
    )
    valor_total_pedido = Pedido.valor_total + case(
        (
            Pedido.frete_tipo == 'Excursão',
            taxa_excursao_centavos('Excursão') / 100,
        ),
        else_=0,
    )
    estatisticas = db.session.query(
        db.func.coalesce(
            db.func.sum(case((filtro_pagamentos, valor_total_pedido), else_=0)),
            0,
        ),
        db.func.sum(case((filtro_pagamentos, 1), else_=0)),
        db.func.sum(case((filtro_abandonos, 1), else_=0)),
        db.func.coalesce(
            db.func.sum(case((filtro_abandonos, valor_total_pedido), else_=0)),
            0,
        ),
        db.func.sum(case((filtro_abertos, 1), else_=0)),
        db.func.sum(case((filtro_abertos_periodo, 1), else_=0)),
    ).filter(
        Pedido.status.in_(('ABERTO', 'PAGAMENTO', *STATUS_PEDIDOS_PAGOS, 'ABANDONADO'))
    ).one()
    fat, qtd_vendas, abandonos, valor_perdido, abertos, abertos_periodo = estatisticas
    fat = float(fat or 0)
    qtd_vendas = int(qtd_vendas or 0)
    abandonos = int(abandonos or 0)
    valor_perdido = float(valor_perdido or 0)
    abertos = int(abertos or 0)
    abertos_periodo = int(abertos_periodo or 0)

    clientes_compras = {
        nome: quantidade
        for nome, quantidade in _consulta_clientes_dashboard(filtro_pagamentos).all()
    }
    fretes = {}
    for tipo, quantidade in _consulta_fretes_dashboard(filtro_pagamentos).all():
        tipo_normalizado = tipo or 'Não Selecionado'
        fretes[tipo_normalizado] = fretes.get(tipo_normalizado, 0) + quantidade
    itens_vendidos = db.session.query(Pedido.id, Pedido.itens).filter(
        filtro_pagamentos,
    ).order_by(Pedido.id.asc()).all()
    pecas = 0
    produtos_vendidos = {}
    for _, itens_json in itens_vendidos:
        if itens_json and itens_json != '[]':
            for item in json.loads(itens_json):
                pecas += item['quantidade']
                nome_base = item['nome']
                produtos_vendidos[nome_base] = (
                    produtos_vendidos.get(nome_base, 0) + item['quantidade']
                )

    produtos_estoque = Produto.query.options(load_only(
        Produto.id,
        Produto.preco,
        Produto.preco_p,
        Produto.preco_m,
        Produto.preco_g,
        Produto.preco_gg,
        Produto.grade,
        Produto.variantes,
        Produto.estoque_p,
        Produto.estoque_m,
        Produto.estoque_g,
        Produto.estoque_gg,
    )).all()
    total_financeiro_estoque = round(sum(
        max(0, int(tamanho.get('estoque') or 0)) * float(tamanho['preco'])
        for produto in produtos_estoque
        for variante in variantes_do_produto(produto)
        for tamanho in variante.get('tamanhos', [])
    ), 2)

    total_iniciados = abandonos + abertos_periodo + qtd_vendas
    taxa_abandono = (abandonos / total_iniciados * 100) if total_iniciados > 0 else 0
    ticket_medio = (fat / qtd_vendas) if qtd_vendas > 0 else 0
    top_produtos = sorted(produtos_vendidos.items(), key=lambda x: x[1], reverse=True)[:5]
    top_clientes = sorted(clientes_compras.items(), key=lambda x: x[1], reverse=True)[:5]

    prod_risco = db.session.query(
        Produto.nome,
        Produto.estoque_p,
        Produto.estoque_m,
        Produto.estoque_g,
        Produto.estoque_gg,
    ).filter(
        or_(
            Produto.estoque_p <= 5,
            Produto.estoque_m <= 5,
            Produto.estoque_g <= 5,
            Produto.estoque_gg <= 5,
        )
    ).all()
    risco_ruptura = [
        {
            "nome": nome,
            "estoque": f"P:{estoque_p} M:{estoque_m} G:{estoque_g} GG:{estoque_gg}",
        }
        for nome, estoque_p, estoque_m, estoque_g, estoque_gg in prod_risco
    ]

    dados = {
        "kpis": {"faturamento": fat, "ticket_medio": ticket_medio, "pecas_vendidas": pecas, "taxa_abandono": taxa_abandono, "valor_perdido": valor_perdido, "total_financeiro_estoque": total_financeiro_estoque},
        "graficos": {"produtos_labels": [x[0][:15]+"..." for x in top_produtos], "produtos_data": [x[1] for x in top_produtos], "clientes_labels": [x[0][:18]+"..." for x in top_clientes], "clientes_data": [x[1] for x in top_clientes], "fretes_labels": list(fretes.keys()), "fretes_data": list(fretes.values())},
        "periodo": {"inicio": inicio.date().isoformat() if inicio else None, "fim": (fim_exclusivo - timedelta(days=1)).date().isoformat() if fim_exclusivo else None},
        "atuais": {"pedidos_abertos": abertos},
        "risco_ruptura": risco_ruptura
    }
    _set_admin_panel_cache(chave_cache, dados)
    resposta = jsonify(dados)
    resposta.headers['Cache-Control'] = 'private, no-store'
    return resposta


def _consulta_clientes_dashboard(filtro_pagamentos):
    cliente_nome = db.func.coalesce(
        db.func.nullif(Pedido.nome_cliente, ''),
        Usuario.nome,
        'Cliente não identificado',
    ).label('cliente_nome')
    return db.session.query(
        cliente_nome,
        db.func.count(Pedido.id),
    ).outerjoin(
        Usuario,
        Usuario.id == Pedido.usuario_id,
    ).filter(
        filtro_pagamentos,
    ).group_by(
        cliente_nome,
    )


def _consulta_fretes_dashboard(filtro_pagamentos):
    return db.session.query(
        Pedido.frete_tipo,
        db.func.count(Pedido.id),
    ).filter(
        filtro_pagamentos,
    ).group_by(
        Pedido.frete_tipo,
    )


@main_bp.route('/api/admin/relatorios')
def api_admin_relatorios():
    if not session.get('admin_logado'): return jsonify({})
    inicio, fim_exclusivo, erro_periodo = limites_periodo_requisicao()
    if erro_periodo:
        return jsonify({"sucesso": False, "mensagem": erro_periodo}), 400
    hoje = datetime.now(FUSO_RECIFE).date()
    if request.args.get('periodo') == 'tudo':
        datas_iniciais = [
            data.date() for data in (
                db.session.query(db.func.min(Visita.data_visita)).scalar(),
                db.session.query(db.func.min(db.func.coalesce(Pedido.data_pagamento, Pedido.data_atualizacao))).scalar(),
            ) if data
        ]
        inicio_data = min((data_local_recife(data) for data in datas_iniciais), default=hoje)
        fim_data = hoje
    elif inicio and fim_exclusivo:
        inicio_data = inicio.date()
        fim_data = (fim_exclusivo - timedelta(days=1)).date()
    else:
        inicio_data = hoje - timedelta(days=6)
        fim_data = hoje

    quantidade_dias = (fim_data - inicio_data).days + 1
    agrupar_por_mes = quantidade_dias > 90
    if agrupar_por_mes:
        cursor = inicio_data.replace(day=1)
        datas_periodo = []
        while cursor <= fim_data:
            datas_periodo.append(cursor)
            cursor = (cursor.replace(day=28) + timedelta(days=4)).replace(day=1)
        datas_labels = [data.strftime('%m/%Y') for data in datas_periodo]
        chaves_indices = {data.strftime('%Y-%m'): indice for indice, data in enumerate(datas_periodo)}
    else:
        datas_periodo = [inicio_data + timedelta(days=indice) for indice in range(quantidade_dias)]
        datas_labels = [data.strftime('%d/%m') for data in datas_periodo]
        chaves_indices = {data.isoformat(): indice for indice, data in enumerate(datas_periodo)}

    acessos_data = [0] * len(datas_labels)
    vendas_data = [0] * len(datas_labels)
    data_inicio_filtro = recife_para_utc(datetime.combine(inicio_data, datetime.min.time()))
    data_fim_filtro = recife_para_utc(datetime.combine(fim_data + timedelta(days=1), datetime.min.time()))
    visitas = Visita.query.filter(
        Visita.data_visita >= data_inicio_filtro,
        Visita.data_visita < data_fim_filtro,
    ).all()
    pedidos = Pedido.query.filter(
        Pedido.status.in_(STATUS_PEDIDOS_PAGOS),
        db.func.coalesce(Pedido.data_pagamento, Pedido.data_atualizacao) >= data_inicio_filtro,
        db.func.coalesce(Pedido.data_pagamento, Pedido.data_atualizacao) < data_fim_filtro,
    ).all()
    for visita in visitas:
        data_local = data_local_recife(visita.data_visita)
        chave = data_local.strftime('%Y-%m') if agrupar_por_mes else data_local.isoformat()
        if chave in chaves_indices:
            acessos_data[chaves_indices[chave]] += 1
    for pedido in pedidos:
        data_local = data_local_recife(data_referencia_pedido(pedido))
        chave = data_local.strftime('%Y-%m') if agrupar_por_mes else data_local.isoformat()
        if chave in chaves_indices:
            vendas_data[chaves_indices[chave]] += 1

    return jsonify({"labels": datas_labels, "acessos": acessos_data, "vendas": vendas_data, "agrupar_por_mes": agrupar_por_mes})

@main_bp.route('/api/admin/marketing')
def api_admin_marketing():
    if not session.get('admin_logado'): return jsonify({})
    inicio, fim_exclusivo, erro_periodo = limites_periodo_requisicao()
    if erro_periodo:
        return jsonify({"sucesso": False, "mensagem": erro_periodo}), 400
    if inicio is None and fim_exclusivo is None and request.args.get('periodo') != 'tudo':
        fim_exclusivo = datetime.utcnow()
        inicio = fim_exclusivo - timedelta(days=30)

    filtros_visitas = []
    filtros_pedidos = []
    filtros_pedidos_pagos = [Pedido.status.in_(STATUS_PEDIDOS_PAGOS)]
    if inicio:
        filtros_visitas.append(Visita.data_visita >= inicio)
        filtros_pedidos.append(Pedido.data_atualizacao >= inicio)
        filtros_pedidos_pagos.append(db.func.coalesce(Pedido.data_pagamento, Pedido.data_atualizacao) >= inicio)
    if fim_exclusivo:
        filtros_visitas.append(Visita.data_visita < fim_exclusivo)
        filtros_pedidos.append(Pedido.data_atualizacao < fim_exclusivo)
        filtros_pedidos_pagos.append(db.func.coalesce(Pedido.data_pagamento, Pedido.data_atualizacao) < fim_exclusivo)

    visitas = Visita.query.filter(*filtros_visitas).count()
    pedidos_iniciados = Pedido.query.filter(*filtros_pedidos).count()
    pedidos_pagos = Pedido.query.filter(*filtros_pedidos_pagos).count()
    taxa_conversao = (pedidos_pagos / visitas * 100) if visitas > 0 else 0
    
    filtros_abandonados = [Pedido.status == 'ABANDONADO']
    if inicio:
        filtros_abandonados.append(Pedido.data_atualizacao >= inicio)
    if fim_exclusivo:
        filtros_abandonados.append(Pedido.data_atualizacao < fim_exclusivo)
    abandonados_db = Pedido.query.with_entities(Pedido.itens).filter(*filtros_abandonados).all()
    prod_abandonados = {}
    for (itens_pedido,) in abandonados_db:
        if itens_pedido and itens_pedido != '[]':
            for item in json.loads(itens_pedido):
                nome = item['nome']
                prod_abandonados[nome] = prod_abandonados.get(nome, 0) + item['quantidade']
    
    top_abandonados = sorted(prod_abandonados.items(), key=lambda x: x[1], reverse=True)[:5]
    usuarios_marketing = []
    if request.args.get('resumo') != '1':
        usuarios_marketing = Usuario.query.order_by(Usuario.nome.asc()).all()
    return jsonify({
        "funil": {"visitas": visitas, "iniciados": pedidos_iniciados, "pagos": pedidos_pagos},
        "conversao": taxa_conversao,
        "top_abandonados": [{"nome": x[0], "qtd": x[1]} for x in top_abandonados],
        "usuarios": [{"id": u.id, "nome": u.nome, "whatsapp": u.whatsapp or "Não informado", "email": u.email} for u in usuarios_marketing]
    })

@main_bp.route('/api/admin/usuarios')
def api_admin_usuarios():
    if not session.get('admin_logado'):
        return jsonify([]), 403
    usuarios = Usuario.query.options(selectinload(Usuario.pedidos)).order_by(Usuario.nome.asc()).all()
    return jsonify([{
        "id": u.id,
        "nome": u.nome,
        "email": u.email,
        "whatsapp": u.whatsapp or "Não informado",
        "whatsapp_url": link_whatsapp_cliente(u.whatsapp),
        "especial": u.cliente_especial,
        "pedido_sem_minimo": u.pedido_sem_minimo,
        "pedidos": sum(1 for pedido in u.pedidos if pedido.status in STATUS_PEDIDOS_PAGOS),
        "total_pedidos": len(u.pedidos),
        "valores_pedidos": [
            recalcular_total_pedido(pedido)[1]
            for pedido in u.pedidos
            if pedido.itens and pedido.itens != '[]'
        ],
    } for u in usuarios])

@main_bp.route('/api/admin/usuarios/<int:usuario_id>/pedidos')
def api_admin_historico_pedidos_usuario(usuario_id):
    if not session.get('admin_logado'):
        return jsonify({"sucesso": False, "mensagem": "Não autorizado."}), 403

    usuario = db.session.get(Usuario, usuario_id)
    if not usuario:
        return jsonify({"sucesso": False, "mensagem": "Usuário não encontrado."}), 404

    pedidos = Pedido.query.filter_by(usuario_id=usuario.id).order_by(
        Pedido.data_atualizacao.desc(),
        Pedido.id.desc(),
    ).all()
    resultado = []
    for pedido in pedidos:
        try:
            itens = json.loads(pedido.itens or '[]')
        except (TypeError, json.JSONDecodeError):
            current_app.logger.exception('Itens inválidos no histórico do pedido %s.', pedido.id)
            return jsonify({"sucesso": False, "mensagem": "Não foi possível carregar os itens do histórico de pedidos."}), 500
        if not isinstance(itens, list) or any(not isinstance(item, dict) for item in itens):
            current_app.logger.error('Formato inválido dos itens no histórico do pedido %s.', pedido.id)
            return jsonify({"sucesso": False, "mensagem": "Não foi possível carregar os itens do histórico de pedidos."}), 500

        itens_recuperados = False
        if not itens:
            movimentos = EstoqueMovimento.query.options(
                joinedload(EstoqueMovimento.produto)
            ).filter_by(pedido_id=pedido.id).order_by(EstoqueMovimento.id.desc()).all()
            motivos_recuperaveis = {
                'Pedido abandonado',
                'Atualização de pedido em aberto',
                'Cancelamento do pedido',
            }
            for indice, movimento in enumerate(movimentos):
                if movimento.tipo != 'ENTRADA' or movimento.motivo not in motivos_recuperaveis:
                    continue
                lote = [movimento]
                for anterior in movimentos[indice + 1:]:
                    if anterior.tipo != 'ENTRADA' or anterior.motivo != movimento.motivo:
                        break
                    lote.append(anterior)
                itens = [{
                    'id': item.produto_id,
                    'nome': item.produto.nome if item.produto else f'Produto removido (ID {item.produto_id})',
                    'referencia': item.produto.codigo if item.produto else '-',
                    'cor': item.cor,
                    'tamanho': item.tamanho,
                    'quantidade': item.quantidade,
                    'preco': None,
                } for item in lote]
                itens_recuperados = True
                break

        ids_produtos = {
            int(item['id']) for item in itens
            if str(item.get('id', '')).isdigit()
        }
        produtos_por_id = {
            produto.id: produto
            for produto in Produto.query.filter(Produto.id.in_(ids_produtos)).all()
        } if ids_produtos else {}
        itens_formatados = []
        for item in itens:
            produto_id = int(item['id']) if str(item.get('id', '')).isdigit() else None
            produto = produtos_por_id.get(produto_id)
            referencia = (
                produto.codigo if produto and produto.codigo
                else item.get('referencia') or item.get('codigo')
            )
            item_formatado = {
                "id": item.get('id'),
                "nome": item.get('nome') or 'Item sem nome',
                "cor": item.get('cor'),
                "tamanho": item.get('tamanho'),
                "quantidade": item.get('quantidade') or 0,
                "preco_unitario": item.get('preco'),
            }
            if referencia:
                item_formatado['referencia'] = referencia
            itens_formatados.append(item_formatado)
        data_referencia = data_referencia_pedido(pedido)
        subtotal_itens, total_pedido = (
            (None, None)
            if itens_recuperados
            else recalcular_total_pedido(pedido)
        )
        if itens_recuperados:
            frete = None
        elif pedido.frete_tipo == 'Excursão':
            frete = taxa_excursao_centavos(pedido.frete_tipo) / 100
        else:
            frete = pedido.frete_estimado or 0
        resultado.append({
            "id": pedido.id,
            "status": pedido.status,
            "subtotal_itens": subtotal_itens,
            "frete": frete,
            "frete_tipo": pedido.frete_tipo,
            "total_pedido": total_pedido,
            "forma_pagamento": pedido.forma_pagamento,
            "data": utc_para_recife(data_referencia).strftime('%d/%m/%Y %H:%M') if data_referencia else "Data não informada",
            "itens_recuperados": itens_recuperados,
            "itens": itens_formatados,
        })
    return jsonify(resultado)

@main_bp.route('/api/admin/usuarios', methods=['POST'])
def api_admin_criar_usuario():
    if not session.get('admin_logado'):
        return jsonify({"sucesso": False, "mensagem": "Não autorizado"}), 403
    dados = request.get_json(silent=True) or {}
    nome = re.sub(r'\s+', ' ', str(dados.get('nome') or '').strip())
    whatsapp_normalizado = re.sub(r'\D', '', str(dados.get('whatsapp') or ''))
    if not nome or not whatsapp_normalizado:
        return jsonify({"sucesso": False, "mensagem": "Informe o nome e o WhatsApp do usuário."}), 400
    if len(nome) > 100:
        return jsonify({"sucesso": False, "mensagem": "O nome deve ter no máximo 100 caracteres."}), 400
    if len(whatsapp_normalizado) < 10 or len(whatsapp_normalizado) > 15:
        return jsonify({"sucesso": False, "mensagem": "Informe um número de WhatsApp válido."}), 400
    if any(re.sub(r'\D', '', usuario.whatsapp or '') == whatsapp_normalizado for usuario in Usuario.query.all()):
        return jsonify({"sucesso": False, "mensagem": "Este WhatsApp já está cadastrado."}), 409

    usuario = Usuario(
        nome=nome,
        email=f'whatsapp+{whatsapp_normalizado}@clientes.leyly.local',
        senha=generate_password_hash(secrets.token_urlsafe(32), method='pbkdf2:sha256'),
        whatsapp=whatsapp_normalizado,
        pedido_sem_minimo=bool(dados.get('pedido_sem_minimo')),
        cliente_especial=bool(dados.get('especial')),
    )
    db.session.add(usuario)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({"sucesso": False, "mensagem": "Não foi possível cadastrar: este WhatsApp já está associado a uma conta."}), 409
    return jsonify({"sucesso": True, "id": usuario.id})

@main_bp.route('/api/admin/usuarios/<int:usuario_id>/especial', methods=['POST'])
def api_admin_marcar_usuario_especial(usuario_id):
    if not session.get('admin_logado'):
        return jsonify({"sucesso": False, "mensagem": "Não autorizado"}), 403
    usuario = Usuario.query.get(usuario_id)
    if not usuario:
        return jsonify({"sucesso": False, "mensagem": "Usuário não encontrado"}), 404
    dados = request.get_json(silent=True) or {}
    usuario.cliente_especial = bool(dados.get('especial'))
    db.session.commit()
    return jsonify({"sucesso": True, "especial": usuario.cliente_especial})

@main_bp.route('/api/admin/usuarios/<int:usuario_id>/pedido-sem-minimo', methods=['POST'])
def api_admin_marcar_usuario_sem_minimo(usuario_id):
    if not session.get('admin_logado'):
        return jsonify({"sucesso": False, "mensagem": "Não autorizado"}), 403
    usuario = db.session.get(Usuario, usuario_id)
    if not usuario:
        return jsonify({"sucesso": False, "mensagem": "Usuário não encontrado"}), 404
    dados = request.get_json(silent=True) or {}
    usuario.pedido_sem_minimo = bool(dados.get('pedido_sem_minimo'))
    db.session.commit()
    return jsonify({"sucesso": True, "pedido_sem_minimo": usuario.pedido_sem_minimo})

def _json_resposta(resposta):
    try:
        return resposta.json() or {}
    except ValueError:
        return {}


def _mensagem_erro_superfrete(dados, status_code):
    if isinstance(dados, dict):
        mensagem = dados.get('message') or dados.get('error')
        if mensagem:
            return str(mensagem)
    return f'A SuperFrete recusou a solicitação (HTTP {status_code}).'


def _url_impressao_superfrete(dados):
    if not isinstance(dados, dict):
        return None
    candidatos = [dados, dados.get('data'), dados.get('purchase')]
    for candidato in candidatos:
        if not isinstance(candidato, dict):
            continue
        impressao = candidato.get('print')
        if isinstance(impressao, dict) and impressao.get('url'):
            return impressao['url']
        if candidato.get('url'):
            return candidato['url']
        pedidos = candidato.get('orders')
        if isinstance(pedidos, list):
            for pedido in pedidos:
                if isinstance(pedido, dict):
                    impressao = pedido.get('print')
                    if isinstance(impressao, dict) and impressao.get('url'):
                        return impressao['url']
    return None


def _finalizar_etiqueta_superfrete(pedido, base_url, headers):
    try:
        resposta_checkout = requests.post(
            f'{base_url}/api/v0/checkout',
            json={'orders': [pedido.superfrete_order_id]},
            headers=headers,
            timeout=20,
        )
    except requests.RequestException:
        return jsonify({"sucesso": False, "mensagem": "O envio foi criado, mas não foi possível concluir o pagamento da etiqueta. Tente novamente."}), 502
    dados_checkout = _json_resposta(resposta_checkout)
    if not resposta_checkout.ok or (isinstance(dados_checkout, dict) and dados_checkout.get('success') is False):
        mensagem = _mensagem_erro_superfrete(dados_checkout, resposta_checkout.status_code)
        if resposta_checkout.ok:
            mensagem = 'Não foi possível concluir o pagamento da etiqueta na SuperFrete.'
        return jsonify({"sucesso": False, "mensagem": mensagem}), 502

    compra = dados_checkout.get('purchase', {}) if isinstance(dados_checkout, dict) else {}
    pedidos_comprados = compra.get('orders', []) if isinstance(compra, dict) else []
    dados_etiqueta = next((item for item in pedidos_comprados if str(item.get('id')) == pedido.superfrete_order_id), None) if isinstance(pedidos_comprados, list) else None
    if not dados_etiqueta and isinstance(pedidos_comprados, list) and pedidos_comprados:
        dados_etiqueta = pedidos_comprados[0]
    if isinstance(dados_etiqueta, dict):
        pedido.superfrete_tracking = dados_etiqueta.get('tracking') or pedido.superfrete_tracking
    url_etiqueta = _url_impressao_superfrete(dados_checkout)
    if not url_etiqueta:
        try:
            resposta_impressao = requests.post(
                f'{base_url}/api/v0/tag/print',
                json={'orders': [pedido.superfrete_order_id]},
                headers=headers,
                timeout=15,
            )
            dados_impressao = _json_resposta(resposta_impressao)
            if resposta_impressao.ok:
                url_etiqueta = _url_impressao_superfrete(dados_impressao)
        except requests.RequestException:
            url_etiqueta = None
    if not url_etiqueta or not str(url_etiqueta).startswith('https://'):
        db.session.commit()
        return jsonify({"sucesso": False, "mensagem": "A etiqueta foi paga, mas a SuperFrete não retornou um link PDF válido. Tente reimprimir."}), 502
    db.session.commit()
    return jsonify({"sucesso": True, "url_etiqueta": url_etiqueta, "reimpressao": False})


@main_bp.route('/api/admin/gerar-etiqueta/<int:pedido_id>', methods=['POST'])
@role_required('admin', 'vendedora')
def api_gerar_etiqueta(pedido_id):
    if not session.get('admin_logado'):
        return jsonify({"sucesso": False, "mensagem": "Não autorizado."}), 403
    pedido = Pedido.query.get(pedido_id)
    if not pedido:
        return jsonify({"sucesso": False, "mensagem": "Pedido não encontrado."}), 404
    if pedido.status not in {'PAGO', 'SEPARACAO', 'ENVIADO', 'CONCLUIDO'}:
        return jsonify({"sucesso": False, "mensagem": "Etiqueta disponível apenas para pedidos confirmados."}), 409

    token = (
        current_app.config.get('SUPERFRETE_TOKEN')
        or os.environ.get('SUPERFRETE_TOKEN')
        or os.environ.get('SUPERFRETE_API_TOKEN')
        or ''
    ).strip()
    if not token:
        return jsonify({"sucesso": False, "mensagem": "SuperFrete não configurada. Defina SUPERFRETE_TOKEN no Render."}), 503

    base_url = str(current_app.config.get('SUPERFRETE_BASE_URL') or 'https://api.superfrete.com').rstrip('/')
    email_contato = current_app.config.get('SUPERFRETE_EMAIL') or current_app.config.get('ADMIN_EMAIL') or ''
    user_agent = f"LeylyModaFitness/1.0 ({email_contato})" if email_contato else 'LeylyModaFitness/1.0'
    headers = {
        'Authorization': f'Bearer {token}',
        'Accept': 'application/json',
        'Content-Type': 'application/json',
        'User-Agent': user_agent,
    }

    if pedido.superfrete_order_id:
        try:
            resposta_info = requests.get(
                f'{base_url}/api/v0/order/info/{pedido.superfrete_order_id}',
                headers=headers,
                timeout=15,
            )
        except requests.RequestException:
            return jsonify({"sucesso": False, "mensagem": "Não foi possível consultar a etiqueta na SuperFrete."}), 502
        dados_info = _json_resposta(resposta_info)
        if not resposta_info.ok:
            return jsonify({"sucesso": False, "mensagem": _mensagem_erro_superfrete(dados_info, resposta_info.status_code)}), 502
        detalhes = dados_info.get('data', dados_info) if isinstance(dados_info, dict) else {}
        if not isinstance(detalhes, dict):
            detalhes = {}
        status_superfrete = str(detalhes.get('status') or '').casefold()
        if status_superfrete != 'pending':
            try:
                resposta_impressao = requests.post(
                    f'{base_url}/api/v0/tag/print',
                    json={'orders': [pedido.superfrete_order_id]},
                    headers=headers,
                    timeout=15,
                )
            except requests.RequestException:
                return jsonify({"sucesso": False, "mensagem": "A etiqueta existe, mas não foi possível gerar o link de impressão."}), 502
            dados_impressao = _json_resposta(resposta_impressao)
            url_etiqueta = _url_impressao_superfrete(dados_impressao)
            if not resposta_impressao.ok or not url_etiqueta:
                return jsonify({"sucesso": False, "mensagem": _mensagem_erro_superfrete(dados_impressao, resposta_impressao.status_code)}), 502
            return jsonify({"sucesso": True, "url_etiqueta": url_etiqueta, "reimpressao": True})
        return _finalizar_etiqueta_superfrete(pedido, base_url, headers)

    try:
        correspondencia_cep = re.search(
            r'(?<!\d)(?:\d{2}[\s.-]*\d{3}|\d{5})[\s.-]*\d{3}(?!\d)',
            str(pedido.endereco or ''),
        )
        cep_destino = re.sub(r'\D', '', correspondencia_cep.group(0)) if correspondencia_cep else ''
        if len(cep_destino) != 8:
            return jsonify({"sucesso": False, "mensagem": "O endereço do pedido precisa ter um CEP válido antes de emitir a etiqueta."}), 400
        resposta_cep = requests.get(f'https://viacep.com.br/ws/{cep_destino}/json/', timeout=10)
        destino = _json_resposta(resposta_cep)
        if not resposta_cep.ok or destino.get('erro') or not destino.get('logradouro') or not destino.get('localidade') or not destino.get('uf'):
            return jsonify({"sucesso": False, "mensagem": "Não foi possível validar o endereço de entrega pelo CEP."}), 400

        resposta_enderecos = requests.get(
            f'{base_url}/api/v0/user/addresses',
            headers=headers,
            timeout=15,
        )
        dados_enderecos = _json_resposta(resposta_enderecos)
        if not resposta_enderecos.ok:
            return jsonify({"sucesso": False, "mensagem": _mensagem_erro_superfrete(dados_enderecos, resposta_enderecos.status_code)}), 502
        enderecos = dados_enderecos.get('data', dados_enderecos) if isinstance(dados_enderecos, dict) else dados_enderecos
        if not isinstance(enderecos, list) or not enderecos:
            return jsonify({"sucesso": False, "mensagem": "Cadastre um endereço de remetente na conta SuperFrete antes de emitir etiquetas."}), 409
        remetente = next((endereco for endereco in enderecos if endereco.get('is_primary')), enderecos[0])
        remetente = {
            'name': remetente.get('name') or current_app.config.get('SUPERFRETE_SENDER_NAME') or '',
            'postal_code': re.sub(r'\D', '', str(remetente.get('postal_code') or '')),
            'address': remetente.get('address') or '',
            'number': str(remetente.get('number') or ''),
            'complement': remetente.get('complement') or None,
            'district': remetente.get('district') or 'NA',
            'city': remetente.get('city') or '',
            'state_abbr': str(remetente.get('state_abbr') or '').upper(),
        }
        if not all(remetente[campo] for campo in ('name', 'postal_code', 'address', 'city', 'state_abbr')):
            return jsonify({"sucesso": False, "mensagem": "Complete o endereço principal de remetente na conta SuperFrete."}), 409

        tipo_frete = str(pedido.frete_tipo or '').casefold()
        if 'jadlog' in tipo_frete:
            servicos_permitidos = {'3'}
        elif 'sedex' in tipo_frete:
            servicos_permitidos = {'2'}
        elif 'pac' in tipo_frete:
            servicos_permitidos = {'1'}
        elif 'correios' in tipo_frete:
            servicos_permitidos = {'1', '2'}
        else:
            return jsonify({"sucesso": False, "mensagem": "Este pedido não usa Correios ou Jadlog e não pode gerar etiqueta SuperFrete."}), 409

        itens = json.loads(pedido.itens or '[]')
        peso_gramas = peso_total_carrinho(itens, current_app.config['PESO_PRODUTO_GRAMAS'])
        pacote = {
            'height': current_app.config['SUPERFRETE_PACKAGE_HEIGHT_CM'],
            'width': current_app.config['SUPERFRETE_PACKAGE_WIDTH_CM'],
            'length': current_app.config['SUPERFRETE_PACKAGE_LENGTH_CM'],
            'weight': max(0.1, peso_gramas / 1000),
        }
        subtotal = sum(float(item.get('preco') or 0) * int(item.get('quantidade') or 0) for item in itens)
        resposta_cotacao = requests.post(
            f'{base_url}/api/v0/calculator',
            json={
                'from': {'postal_code': remetente['postal_code']},
                'to': {'postal_code': cep_destino},
                'package': pacote,
                'services': ','.join(sorted(servicos_permitidos)),
                'options': {'own_hand': False, 'receipt': False, 'insurance_value': round(subtotal, 2)},
            },
            headers=headers,
            timeout=20,
        )
        dados_cotacao = _json_resposta(resposta_cotacao)
        if not resposta_cotacao.ok:
            return jsonify({"sucesso": False, "mensagem": _mensagem_erro_superfrete(dados_cotacao, resposta_cotacao.status_code)}), 502
        cotacoes = dados_cotacao.get('data', dados_cotacao) if isinstance(dados_cotacao, dict) else dados_cotacao
        if not isinstance(cotacoes, list):
            cotacoes = []
        servicos = [
            servico for servico in cotacoes
            if isinstance(servico, dict)
            and str(servico.get('id')) in servicos_permitidos
            and not servico.get('has_error', servico.get('hasError', False))
        ]
        servico = min(servicos, key=lambda item: float(item.get('price') or 0), default=None)
        if not servico or float(servico.get('price') or 0) <= 0:
            return jsonify({"sucesso": False, "mensagem": "Não há serviço SuperFrete disponível para o CEP e forma de envio deste pedido."}), 409

        endereco_numero = re.search(r',\s*(?:n(?:úmero|umero|[º°o])?\.?\s*)?(\d{1,10})(?=\s*(?:,| - |$))', pedido.endereco or '', re.IGNORECASE)
        nome_destinatario = (pedido.nome_cliente or (pedido.usuario.nome if pedido.usuario else ''))[:50]
        destinatario = {
            'name': nome_destinatario,
            'phone': re.sub(r'\D', '', str(pedido.usuario.whatsapp or '')) if pedido.usuario else '',
            'address': destino['logradouro'][:50],
            'number': endereco_numero.group(1) if endereco_numero else '',
            'district': (destino.get('bairro') or 'NA')[:50],
            'city': destino['localidade'][:50],
            'state_abbr': str(destino['uf']).upper(),
            'postal_code': cep_destino,
        }
        email_destinatario = pedido.usuario.email if pedido.usuario else ''
        if email_destinatario and not email_destinatario.casefold().endswith('@clientes.leyly.local'):
            destinatario['email'] = email_destinatario
        produtos_declarados = [
            {
                'name': str(item.get('nome') or 'Produto')[:100],
                'quantity': int(item.get('quantidade') or 0),
                'unitary_value': round(float(item.get('preco') or 0), 2),
            }
            for item in itens if int(item.get('quantidade') or 0) > 0
        ]
        resposta_carrinho = requests.post(
            f'{base_url}/api/v0/cart',
            json={
                'from': remetente,
                'to': destinatario,
                'service': int(servico['id']),
                'volumes': [pacote],
                'products': produtos_declarados,
                'options': {'insurance_value': round(subtotal, 2), 'non_commercial': True},
                'platform': 'Leyly/1.0',
            },
            headers=headers,
            timeout=20,
        )
        dados_carrinho = _json_resposta(resposta_carrinho)
        if not resposta_carrinho.ok:
            return jsonify({"sucesso": False, "mensagem": _mensagem_erro_superfrete(dados_carrinho, resposta_carrinho.status_code)}), 502
        carrinho = dados_carrinho.get('data', dados_carrinho) if isinstance(dados_carrinho, dict) else {}
        pedido.superfrete_order_id = str(carrinho.get('id') or '') if isinstance(carrinho, dict) else ''
        if not pedido.superfrete_order_id:
            return jsonify({"sucesso": False, "mensagem": "A SuperFrete não retornou o identificador do envio."}), 502
        db.session.commit()
    except (requests.RequestException, TypeError, ValueError, KeyError) as erro:
        db.session.rollback()
        current_app.logger.exception('Falha ao preparar etiqueta SuperFrete do pedido %s.', pedido_id)
        return jsonify({"sucesso": False, "mensagem": f"Não foi possível preparar a etiqueta: {erro}"}), 502

    return _finalizar_etiqueta_superfrete(pedido, base_url, headers)

# ==========================================
# CHECKOUT E VALIDAÇÃO DE ESTOQUE
# ==========================================
@main_bp.route('/api/cliente/identificar', methods=['POST'])
@login_required
def api_cliente_identificar():
    dados = request.get_json(silent=True) or {}
    nome, whatsapp, erro = validar_identificacao_cliente(
        dados.get('nome'),
        dados.get('whatsapp'),
    )
    if erro:
        return jsonify({"sucesso": False, "mensagem": erro}), 400

    current_user.nome = nome
    current_user.whatsapp = whatsapp
    session[CHAVE_NOME_CARRINHO_VISITANTE] = nome
    session[CHAVE_WHATSAPP_CARRINHO_VISITANTE] = whatsapp
    db.session.commit()
    return jsonify({"sucesso": True, "nome_cliente": nome, "whatsapp": whatsapp})


@main_bp.route('/api/carrinho/visitante', methods=['GET', 'POST'])
def api_carrinho_visitante():
    if current_user.is_authenticated:
        return jsonify({"sucesso": False, "mensagem": "Use a sincronização da sua conta para atualizar o pedido."}), 409

    token_hash = hash_token_carrinho_visitante()
    if request.method == 'GET':
        carrinho_visitante = (
            CarrinhoVisitante.query.filter_by(session_token_hash=token_hash).first()
            if token_hash else None
        )
        if not carrinho_visitante or carrinho_visitante.status != 'ABERTO':
            return jsonify({
                "sucesso": True,
                "carrinho": [],
                "nome_cliente": session.get(CHAVE_NOME_CARRINHO_VISITANTE),
                "whatsapp": session.get(CHAVE_WHATSAPP_CARRINHO_VISITANTE),
                "frete_tipo": 'Correios',
                "frete": 0,
            })
        ultima_atividade = (
            carrinho_visitante.ultima_atividade_cliente_em
            or carrinho_visitante.data_atualizacao
            or carrinho_visitante.criado_em
        )
        if ultima_atividade <= datetime.utcnow() - timedelta(minutes=TEMPO_INATIVIDADE_CARRINHO_MINUTOS):
            carrinho_visitante.status = 'ABANDONADO'
            db.session.commit()
            return jsonify({
                "sucesso": True,
                "carrinho": [],
                "nome_cliente": carrinho_visitante.nome_cliente,
                "whatsapp": carrinho_visitante.whatsapp,
                "frete_tipo": carrinho_visitante.frete_tipo or 'Correios',
                "frete": carrinho_visitante.frete_estimado or 0,
            })
        try:
            itens = json.loads(carrinho_visitante.itens or '[]')
        except (TypeError, json.JSONDecodeError):
            current_app.logger.exception(
                'Não foi possível recuperar o carrinho visitante %s.',
                carrinho_visitante.id,
            )
            return jsonify({"sucesso": False, "mensagem": "Não foi possível recuperar sua sacola."}), 500
        return jsonify({
            "sucesso": True,
            "carrinho": itens,
            "nome_cliente": carrinho_visitante.nome_cliente,
            "whatsapp": carrinho_visitante.whatsapp,
            "frete_tipo": carrinho_visitante.frete_tipo or 'Correios',
            "frete": carrinho_visitante.frete_estimado or 0,
        })

    if not compras_ativas():
        return jsonify({"sucesso": False, "mensagem": "As compras estão temporariamente pausadas. Tente novamente mais tarde."}), 409

    limpar_carrinhos_visitantes_expirados()
    dados = request.get_json(silent=True) or {}
    atividade_cliente = dados.get('atividade_cliente', True)
    if not isinstance(atividade_cliente, bool):
        return jsonify({"sucesso": False, "mensagem": "A atividade informada é inválida."}), 400
    if 'nome' in dados or 'whatsapp' in dados:
        nome, whatsapp, erro = validar_identificacao_cliente(
            dados.get('nome'),
            dados.get('whatsapp'),
        )
        if erro:
            return jsonify({"sucesso": False, "mensagem": erro}), 400
        session[CHAVE_NOME_CARRINHO_VISITANTE] = nome
        session[CHAVE_WHATSAPP_CARRINHO_VISITANTE] = whatsapp

    nome_cliente = session.get(CHAVE_NOME_CARRINHO_VISITANTE)
    whatsapp_cliente = session.get(CHAVE_WHATSAPP_CARRINHO_VISITANTE)
    novos_itens = dados.get('carrinho', [])
    if not isinstance(novos_itens, list):
        return jsonify({"sucesso": False, "mensagem": "Os itens da sacola são inválidos."}), 400
    novos_itens = deduplicar_itens_por_variacao(novos_itens)
    if novos_itens:
        carrinho_existente = (
            CarrinhoVisitante.query.filter_by(session_token_hash=token_hash).first()
            if token_hash else None
        )
        if carrinho_existente and carrinho_existente.status == 'ABERTO':
            nome_cliente = nome_cliente or carrinho_existente.nome_cliente
            whatsapp_cliente = whatsapp_cliente or carrinho_existente.whatsapp
        telefone_validacao = formatar_whatsapp_cliente(whatsapp_cliente) or whatsapp_cliente
        nome_cliente, whatsapp_cliente, erro = validar_identificacao_cliente(
            nome_cliente,
            telefone_validacao,
        )
        if erro:
            return jsonify({
                "sucesso": False,
                "mensagem": "Informe seu nome e WhatsApp antes de adicionar produtos.",
                "identificacao_necessaria": True,
            }), 400
        session[CHAVE_NOME_CARRINHO_VISITANTE] = nome_cliente
        session[CHAVE_WHATSAPP_CARRINHO_VISITANTE] = whatsapp_cliente
    if not novos_itens and not token_hash:
        return jsonify({"sucesso": True, "carrinho": []})

    token_hash = token_hash or hash_token_carrinho_visitante(criar=True)
    carrinho_visitante = CarrinhoVisitante.query.filter_by(session_token_hash=token_hash).first()
    if carrinho_visitante and carrinho_visitante.status == 'CONVERTIDO':
        session.pop(CHAVE_SESSAO_CARRINHO_VISITANTE, None)
        token_hash = hash_token_carrinho_visitante(criar=True)
        carrinho_visitante = None
    elif novos_itens and carrinho_visitante and carrinho_visitante.status == 'ABANDONADO':
        session.pop(CHAVE_SESSAO_CARRINHO_VISITANTE, None)
        token_hash = hash_token_carrinho_visitante(criar=True)
        carrinho_visitante = None

    if not novos_itens:
        if carrinho_visitante:
            carrinho_visitante.itens = '[]'
            carrinho_visitante.valor_total = 0
            carrinho_visitante.frete_tipo = 'Correios'
            carrinho_visitante.frete_estimado = 0
            carrinho_visitante.status = 'ABANDONADO'
            carrinho_visitante.data_atualizacao = datetime.utcnow()
            db.session.commit()
        return jsonify({"sucesso": True, "carrinho": []})

    itens_ajustados = []
    quantidades_por_variacao = {}
    for indice, item in enumerate(novos_itens):
        if not isinstance(item, dict):
            return jsonify({"sucesso": False, "mensagem": "Há um item inválido na sacola."}), 400
        try:
            produto_id = int(item.get('id'))
            quantidade = int(item.get('quantidade', 0))
        except (TypeError, ValueError):
            return jsonify({"sucesso": False, "mensagem": "O produto ou a quantidade informada é inválida."}), 400
        if quantidade <= 0:
            return jsonify({"sucesso": False, "mensagem": "A quantidade de um produto é inválida."}), 400

        produto = db.session.get(Produto, produto_id)
        if not produto or not produto.ativo:
            return jsonify({"sucesso": False, "mensagem": "Um produto da sacola não está mais disponível."}), 409
        variante = next(
            (opcao for opcao in variantes_do_produto(produto)
             if chave_cor(opcao.get('cor')) == chave_cor(item.get('cor'))),
            None,
        )
        tamanho = next(
            (opcao for opcao in (variante or {}).get('tamanhos', [])
             if str(opcao.get('nome') or '').casefold() == str(item.get('tamanho') or '').casefold()),
            None,
        )
        preco = float(tamanho.get('preco') or 0) if tamanho else 0
        if not tamanho or preco <= 0:
            return jsonify({"sucesso": False, "mensagem": f"O produto '{produto.nome}' está sem preço ou indisponível no estoque."}), 409

        cor = str(variante.get('cor') or '')
        tamanho_nome = str(tamanho.get('nome') or '')
        chave_variacao = (produto.id, chave_cor(cor), tamanho_nome.casefold())
        quantidade_total = quantidades_por_variacao.get(chave_variacao, 0) + quantidade
        estoque_disponivel = int(tamanho.get('estoque') or 0)
        if quantidade_total > estoque_disponivel:
            return jsonify({
                "sucesso": False,
                "mensagem": f"O item '{produto.nome}' (Tam: {tamanho_nome.upper()}) não possui a quantidade desejada. Restam {estoque_disponivel} unidades.",
                "item_indisponivel": {
                    'id': produto.id,
                    'nome': produto.nome,
                    'cor': cor,
                    'tamanho': tamanho_nome,
                },
                "estoque_disponivel": estoque_disponivel,
            }), 409
        quantidades_por_variacao[chave_variacao] = quantidade_total
        itens_ajustados.append({
            'cartId': f'visitante-{produto.id}-{indice}',
            'id': produto.id,
            'nome': produto.nome,
            'referencia': produto.codigo or '-',
            'imagem': url_for('static', filename=produto.imagem_url) if imagem_disponivel(produto.imagem_url) else '',
            'cor': cor,
            'tamanho': tamanho_nome,
            **precos_para_venda(produto, preco),
            'quantidade': quantidade,
            'estoqueMax': estoque_disponivel,
        })

    frete_tipo_anterior = (
        carrinho_visitante.frete_tipo
        if carrinho_visitante and carrinho_visitante.status == 'ABERTO'
        else 'Correios'
    )
    frete_tipo = normalizar_tipo_frete(dados.get('frete_tipo'), frete_tipo_anterior)
    frete_excursao_centavos = taxa_excursao_centavos(frete_tipo)
    subtotal_centavos = sum(
        round(float(item['preco']) * 100) * int(item['quantidade'])
        for item in itens_ajustados
    )
    if not carrinho_visitante:
        carrinho_visitante = CarrinhoVisitante(session_token_hash=token_hash)
        db.session.add(carrinho_visitante)
    carrinho_visitante.status = 'ABERTO'
    carrinho_visitante.nome_cliente = nome_cliente
    carrinho_visitante.whatsapp = whatsapp_cliente
    carrinho_visitante.itens = json.dumps(itens_ajustados, ensure_ascii=False)
    carrinho_visitante.valor_total = subtotal_centavos / 100
    carrinho_visitante.frete_tipo = frete_tipo
    carrinho_visitante.frete_estimado = frete_excursao_centavos / 100
    carrinho_visitante.data_atualizacao = datetime.utcnow()
    if atividade_cliente:
        carrinho_visitante.ultima_atividade_cliente_em = carrinho_visitante.data_atualizacao
    db.session.commit()
    return jsonify({
        "sucesso": True,
        "carrinho": itens_ajustados,
        "nome_cliente": nome_cliente,
        "whatsapp": whatsapp_cliente,
        "frete_tipo": frete_tipo,
        "frete": frete_excursao_centavos / 100,
    })


@main_bp.route('/api/carrinho/sync', methods=['POST'])
@login_required
def sync_carrinho():
    if not compras_ativas():
        return jsonify({"sucesso": False, "mensagem": "As compras estão temporariamente pausadas. Tente novamente mais tarde."}), 409
    limpar_carrinhos_abandonados()
    dados = request.get_json(silent=True) or {}
    atividade_cliente = dados.get('atividade_cliente', True)
    if not isinstance(atividade_cliente, bool):
        return jsonify({"sucesso": False, "mensagem": "A atividade informada é inválida."}), 400
    novo_carrinho = dados.get('carrinho', [])
    if not isinstance(novo_carrinho, list):
        return jsonify({"sucesso": False, "mensagem": "Os itens da sacola são inválidos."}), 400
    novo_carrinho = deduplicar_itens_por_variacao(novo_carrinho)
    observacao = dados.get('observacao', '')
    if not isinstance(observacao, str) or len(observacao) > 2000:
        return jsonify({"sucesso": False, "mensagem": "A observação deve ter no máximo 2000 caracteres."}), 400
    endereco_envio = dados.get('endereco', '')

    pedido_id_solicitado = dados.get('pedido_id')
    if pedido_id_solicitado is not None:
        try:
            pedido_id_solicitado = int(pedido_id_solicitado)
        except (TypeError, ValueError):
            return jsonify({"sucesso": False, "mensagem": "O identificador do pedido é inválido."}), 400
        pedido = Pedido.query.filter_by(
            id=pedido_id_solicitado,
            usuario_id=current_user.id,
        ).with_for_update().first()
        if not pedido:
            return jsonify({"sucesso": False, "mensagem": "O pedido informado não foi encontrado."}), 404
        if pedido.status not in {'ABERTO', 'ABANDONADO'}:
            if pedido.status == 'CANCELADO' and novo_carrinho:
                pedido = None
            else:
                return jsonify({
                    "sucesso": False,
                    "mensagem": "Este pedido já foi finalizado e não pode mais ser alterado pela sacola.",
                }), 409
    else:
        pedido = (
            Pedido.query.filter_by(usuario_id=current_user.id)
            .order_by(Pedido.data_atualizacao.desc(), Pedido.id.desc())
            .with_for_update()
            .first()
        )
        if pedido and pedido.status not in {'ABERTO', 'PAGAMENTO', 'ABANDONADO'}:
            pedido = None

    pedido_expirado = bool(pedido and (
        pedido.status == 'ABANDONADO'
        or pedido_prazo_pagamento_expirado(pedido)
    ))

    if pedido and pedido.status == 'PAGAMENTO':
        if not novo_carrinho:
            return jsonify({
                "sucesso": False,
                "mensagem": "O pedido já possui um pagamento em andamento e não pode ser esvaziado pela sacola.",
            }), 409
        if not pedido_expirado:
            pedido = None

    if pedido and pedido.status in {'ABERTO', 'PAGAMENTO'} and pedido.itens != '[]':
        itens_antigos = json.loads(pedido.itens)
        for item in itens_antigos:
            prod = Produto.query.get(item['id'])
            if prod:
                atualizar_estoque_variante(
                    prod,
                    item.get('cor'),
                    item['tamanho'],
                    item['quantidade'],
                    origem='PEDIDO',
                    motivo='Atualização de pedido em aberto',
                    pedido_id=pedido.id,
                    usuario_id=current_user.id,
                )
        if pedido_expirado:
            pedido.status = 'ABANDONADO'

    if pedido_expirado:
        pedido = None
    
    if novo_carrinho:
        for item in novo_carrinho:
            prod = db.session.get(Produto, item.get('id'))
            if not prod:
                db.session.rollback()
                return jsonify({"sucesso": False, "mensagem": f"O produto '{item.get('nome', 'selecionado')}' foi removido do catálogo."}), 409
            if not prod.ativo:
                db.session.rollback()
                return jsonify({"sucesso": False, "mensagem": f"O produto '{prod.nome}' está inativo e não pode ser comprado."}), 409

            try:
                quantidade = int(item.get('quantidade', 0))
            except (TypeError, ValueError):
                quantidade = 0
            if quantidade <= 0:
                db.session.rollback()
                return jsonify({"sucesso": False, "mensagem": "A quantidade de um produto é inválida."}), 400
            
            variante_configurada = next((variante for variante in variantes_do_produto(prod) if chave_cor(variante.get('cor')) == chave_cor(item.get('cor'))), None)
            tamanho_configurado = next((tamanho for tamanho in (variante_configurada or {}).get('tamanhos', []) if tamanho['nome'].casefold() == str(item['tamanho']).casefold()), None)
            estoque_disp = int(tamanho_configurado.get('estoque', 0)) if tamanho_configurado else 0
            preco_unitario = float(tamanho_configurado.get('preco') or 0) if tamanho_configurado else 0

            if preco_unitario <= 0:
                db.session.rollback()
                return jsonify({"sucesso": False, "mensagem": f"O produto '{prod.nome}' está sem preço. Atualize o preço no estoque antes de continuar."}), 400
            
            if quantidade > estoque_disp:
                item_indisponivel = {
                    'id': prod.id,
                    'nome': prod.nome,
                    'cor': item.get('cor'),
                    'tamanho': item['tamanho'],
                }
                db.session.rollback()
                return jsonify({
                    "sucesso": False, 
                    "mensagem": f"O item '{prod.nome}' (Tam: {item['tamanho'].upper()}) esgotou ou não possui a quantidade desejada. Restam {estoque_disp} unidades no momento.",
                    "item_indisponivel": item_indisponivel,
                }), 409

    if not novo_carrinho and pedido:
        pedido.itens = '[]'
        pedido.frete_estimado = 0
        pedido.frete_tipo = 'Correios'
        pedido.observacao = None
        recalcular_total_pedido(pedido)
        converter_carrinho_visitante(pedido)
        db.session.commit()
        session.pop(CHAVE_SESSAO_CARRINHO_VISITANTE, None)
        return jsonify({"sucesso": True, "pedido_id": pedido.id, "carrinho": []})

    if not pedido and novo_carrinho:
        pedido = Pedido(usuario_id=current_user.id, status='ABERTO')
        db.session.add(pedido)
        db.session.flush()

    if novo_carrinho:
        carrinho_ajustado = []
        for item in novo_carrinho:
            prod = db.session.get(Produto, item['id'])
            variante_configurada = next(variante for variante in variantes_do_produto(prod) if chave_cor(variante.get('cor')) == chave_cor(item.get('cor')))
            tamanho_configurado = next(tamanho for tamanho in variante_configurada.get('tamanhos', []) if tamanho['nome'].casefold() == str(item['tamanho']).casefold())
            quantidade = int(item['quantidade'])
            carrinho_ajustado.append({
                **item,
                **precos_para_venda(prod, tamanho_configurado['preco']),
                'referencia': prod.codigo or '-',
            })

        for item in novo_carrinho:
            prod = db.session.get(Produto, item['id'])
            quantidade = int(item['quantidade'])
            atualizar_estoque_variante(
                prod,
                item.get('cor'),
                item['tamanho'],
                -quantidade,
                origem='PEDIDO',
                motivo='Pedido em aberto',
                pedido_id=pedido.id,
                usuario_id=current_user.id,
            )

        pedido.itens = json.dumps(carrinho_ajustado)
        frete_tipo = normalizar_tipo_frete(
            dados.get('frete_tipo'),
            normalizar_tipo_frete(pedido.frete_tipo, 'Correios'),
        )
        valor_frete_centavos = taxa_excursao_centavos(frete_tipo)
        pedido.frete_estimado = valor_frete_centavos / 100
        pedido.frete_tipo = frete_tipo
        recalcular_total_pedido(pedido)
        pedido.observacao = observacao.strip() or None
        if endereco_envio: pedido.endereco = endereco_envio
        pedido.status = 'ABERTO'
        pedido.data_atualizacao = datetime.utcnow()
        if atividade_cliente:
            pedido.ultima_atividade_cliente_em = pedido.data_atualizacao
        converter_carrinho_visitante(pedido)
        db.session.commit()
        session.pop(CHAVE_SESSAO_CARRINHO_VISITANTE, None)
        return jsonify({"sucesso": True, "pedido_id": pedido.id, "carrinho": carrinho_ajustado})

    converter_carrinho_visitante(pedido)
    db.session.commit()
    session.pop(CHAVE_SESSAO_CARRINHO_VISITANTE, None)
    return jsonify({"sucesso": True, "pedido_id": pedido.id if pedido else None})

@main_bp.route('/api/carrinho', methods=['GET'])
@login_required
def api_carrinho():
    limpar_carrinhos_abandonados()
    expirar_pedidos_nao_pagos()
    pedido = pedido_atual_do_usuario(current_user.id)
    if not pedido or not pedido.itens or pedido.itens == '[]':
        return jsonify({"sucesso": True, "pedido_id": None, "carrinho": [], "frete": 0, "frete_tipo": 'Não selecionado', "endereco": '', "status": None})

    try:
        itens = json.loads(pedido.itens)
    except (TypeError, json.JSONDecodeError):
        return jsonify({"sucesso": False, "mensagem": "Não foi possível recuperar os itens salvos na sacola."}), 500
    for item in itens:
        produto = db.session.get(Produto, item.get('id'))
        variante = next((variante for variante in variantes_do_produto(produto) if chave_cor(variante.get('cor')) == chave_cor(item.get('cor'))), None) if produto else None
        tamanho = next((tamanho for tamanho in (variante or {}).get('tamanhos', []) if tamanho.get('nome', '').casefold() == str(item.get('tamanho', '')).casefold()), None)
        if produto:
            item['referencia'] = produto.codigo or '-'
        if tamanho:
            item.update(precos_para_venda(produto, tamanho['preco']))
            estoque = int(tamanho.get('estoque', 0))
            if pedido.status in {'ABERTO', 'PAGAMENTO'}:
                estoque += int(item.get('quantidade') or 0)
            item['estoqueMax'] = estoque
    subtotal = sum(float(item.get('preco') or 0) * int(item.get('quantidade') or 0) for item in itens)
    return jsonify({
        "sucesso": True,
        "pedido_id": pedido.id,
        "carrinho": itens,
        "frete": max(0, round(float(pedido.frete_estimado or 0), 2)),
        "frete_tipo": pedido.frete_tipo or 'Não selecionado',
        "endereco": pedido.endereco or '',
        "observacao": pedido.observacao or '',
        "status": pedido.status,
    })

@main_bp.route('/api/carrinho/observacao', methods=['POST'])
@login_required
def salvar_observacao_carrinho():
    dados = request.get_json(silent=True) or {}
    observacao = dados.get('observacao', '')
    if not isinstance(observacao, str) or len(observacao) > 2000:
        return jsonify({"sucesso": False, "mensagem": "A observação deve ter no máximo 2000 caracteres."}), 400
    pedido = pedido_atual_do_usuario(current_user.id)
    if pedido and pedido.status in {'ABERTO', 'PAGAMENTO'} and pedido.itens != '[]':
        pedido.observacao = observacao.strip() or None
        db.session.commit()
    return jsonify({"sucesso": True})

def resposta_checkout_idempotente(registro, payload, status=200):
    if registro:
        registro.resposta_json = json.dumps(payload, ensure_ascii=False)
        registro.resposta_status = status
        try:
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            current_app.logger.exception(
                'Falha ao salvar a resposta idempotente do pedido %s.',
                registro.pedido_id,
            )
            return jsonify({
                "sucesso": False,
                "mensagem": "NÃ£o foi possÃ­vel salvar a resposta do checkout.",
            }), 500
    return jsonify(payload), status


def reservar_idempotencia_checkout(idempotency_key, pedido):
    if not idempotency_key:
        return None, None
    registro = CheckoutIdempotencia(
        idempotency_key=idempotency_key,
        usuario_id=current_user.id,
        pedido_id=pedido.id,
    )
    db.session.add(registro)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        registro_existente = CheckoutIdempotencia.query.filter_by(
            idempotency_key=idempotency_key,
            usuario_id=current_user.id,
        ).first()
        if registro_existente and registro_existente.resposta_json:
            return None, (
                jsonify(json.loads(registro_existente.resposta_json)),
                registro_existente.resposta_status or 200,
            )
        return None, (
            jsonify({
                "sucesso": False,
                "mensagem": "Este checkout jÃ¡ estÃ¡ sendo processado. Aguarde e tente novamente.",
                "checkout_em_processamento": True,
            }),
            409,
        )
    return registro, None


def resposta_checkout_do_pedido(pedido):
    registro = CheckoutIdempotencia.query.filter_by(
        usuario_id=current_user.id,
        pedido_id=pedido.id,
    ).filter(
        CheckoutIdempotencia.resposta_json.isnot(None),
    ).order_by(
        CheckoutIdempotencia.criado_em.desc(),
    ).first()
    if not registro:
        return None
    return (
        jsonify(json.loads(registro.resposta_json)),
        registro.resposta_status or 200,
    )


@main_bp.route('/checkout-mercadopago', methods=['POST'])
@main_bp.route('/checkout-infinitepay', methods=['POST'])
@login_required
def checkout_pagamento():
    if not compras_ativas():
        return jsonify({"sucesso": False, "mensagem": "As compras estão temporariamente pausadas. Tente novamente mais tarde."}), 409
    pedido_pix_expirado = Pedido.query.filter(
        Pedido.usuario_id == current_user.id,
        Pedido.status == 'PAGAMENTO',
        Pedido.forma_pagamento == 'MERCADO_PAGO',
        Pedido.pix_ativo.is_(True),
        Pedido.pix_expira_em <= datetime.utcnow(),
    ).order_by(Pedido.pix_expira_em.asc()).first()
    if pedido_pix_expirado:
        expirar_pedidos_nao_pagos(pedido_id=pedido_pix_expirado.id)
    dados = request.get_json(silent=True) or {}
    idempotency_key = request.headers.get('Idempotency-Key') or dados.get('idempotency_key')
    if idempotency_key is not None:
        idempotency_key = str(idempotency_key).strip()
        if not re.fullmatch(r'[A-Za-z0-9._:-]{8,100}', idempotency_key):
            return jsonify({"sucesso": False, "mensagem": "A chave de checkout é inválida."}), 400
        registro_existente = CheckoutIdempotencia.query.filter_by(
            idempotency_key=idempotency_key,
            usuario_id=current_user.id,
        ).first()
        if registro_existente:
            if registro_existente.resposta_json:
                pedido_id_registrado = registro_existente.pedido_id
                pedido_registrado = db.session.get(Pedido, pedido_id_registrado)
                if pedido_registrado and pedido_registrado.status in STATUS_PEDIDOS_PAGOS:
                    return jsonify({
                        "sucesso": True,
                        "pagamento_confirmado": True,
                        "pedido_id": pedido_registrado.id,
                        "status": pedido_registrado.status,
                    })
                if (
                    pedido_registrado
                    and pedido_registrado.forma_pagamento == 'MERCADO_PAGO'
                    and (
                        pedido_registrado.status == 'EXPIRADO'
                        or not pedido_registrado.pix_ativo
                        or pedido_prazo_pagamento_expirado(pedido_registrado)
                    )
                ):
                    return jsonify({
                        "sucesso": False,
                        "mensagem": "Este QR Code Pix expirou. Recupere o pedido para gerar uma nova cobrança.",
                        "pix_expirado": True,
                        "pedido_id": pedido_registrado.id,
                    }), 410
                return (
                    jsonify(json.loads(registro_existente.resposta_json)),
                    registro_existente.resposta_status or 200,
                )
            return jsonify({
                "sucesso": False,
                "mensagem": "Este checkout já está sendo processado. Aguarde e tente novamente.",
                "checkout_em_processamento": True,
            }), 409
    limpar_carrinhos_abandonados()
    pedido = pedido_atual_do_usuario(current_user.id)
    if pedido and pedido.status == 'PAGAMENTO' and pedido.payment_id:
        if (
            not pedido.pix_ativo
            or pedido_prazo_pagamento_expirado(pedido)
        ):
            return jsonify({
                "sucesso": False,
                "mensagem": "A validade deste Pix está sendo confirmada. Aguarde alguns instantes antes de tentar novamente.",
                "pedido_id": pedido.id,
            }), 409
        resposta_existente = resposta_checkout_do_pedido(pedido)
        if resposta_existente:
            return resposta_existente
        return jsonify({
            "sucesso": False,
            "mensagem": "Este pedido já possui um pagamento Pix em andamento. Use os dados de pagamento exibidos.",
            "pedido_id": pedido.id,
        }), 409
    if pedido and pedido.status == 'ABANDONADO' and pedido.forma_pagamento == 'CARTAO_WHATSAPP':
        resposta_existente = resposta_checkout_do_pedido(pedido)
        if resposta_existente:
            return resposta_existente
        url_whatsapp = url_whatsapp_pedido_cartao(pedido)
        if url_whatsapp:
            return jsonify({
                "success": True,
                "pedido_id": pedido.id,
                "forma_pagamento": 'cartao',
                "url_whatsapp": url_whatsapp,
            })
    
    if not pedido or pedido.itens == '[]': 
        return jsonify({"sucesso": False, "mensagem": "Sua reserva expirou após 45 minutos sem atividade e os itens voltaram ao estoque. Verifique sua sacola, pois algum produto pode ter esgotado."})
    if pedido_prazo_pagamento_expirado(pedido):
        return jsonify({
            "sucesso": False,
            "mensagem": "Este pedido expirou após 45 minutos sem atividade. Volte à loja para montar uma nova sacola.",
        }), 410
    if pedido.status == 'CANCELADO' and pedido.forma_pagamento == 'CARTAO_WHATSAPP':
        return jsonify({"sucesso": False, "mensagem": "Este pedido no cartão foi cancelado. Volte à loja para montar uma nova sacola."}), 409
    if pedido.status == 'CANCELADO':
        return jsonify({
            "sucesso": False,
            "mensagem": "Este pedido foi cancelado. Volte à loja para montar uma nova sacola.",
            "pedido_indisponivel": True,
            "pedido_id": pedido.id,
        }), 409

    metodo_pagamento = dados.get('forma_pagamento', dados.get('metodo_pagamento', 'pix'))
    if not current_user.cliente_especial and metodo_pagamento not in ('pix', 'cartao'):
        return jsonify({"sucesso": False, "mensagem": "Escolha uma forma de pagamento válida."}), 400

    if pedido_prazo_pagamento_expirado(pedido):
        return jsonify({
            "sucesso": False,
            "mensagem": "Este pedido expirou após 45 minutos sem atividade. Volte à loja para montar uma nova sacola.",
        }), 410

    itens_reservados = json.loads(pedido.itens)
    for item in itens_reservados:
        produto = db.session.get(Produto, item.get('id'))
        if not produto:
            return jsonify({"sucesso": False, "mensagem": f"O produto '{item.get('nome', 'selecionado')}' foi removido do catálogo."}), 409
        if not produto.ativo:
            return jsonify({"sucesso": False, "mensagem": f"O produto '{produto.nome}' está inativo e não pode ser comprado."}), 409
        variante = next((variante for variante in variantes_do_produto(produto) if chave_cor(variante.get('cor')) == chave_cor(item.get('cor'))), None)
        tamanho = next((tamanho for tamanho in (variante or {}).get('tamanhos', []) if tamanho.get('nome', '').casefold() == str(item.get('tamanho', '')).casefold()), None)
        if not tamanho or float(tamanho.get('preco') or 0) <= 0:
            return jsonify({"sucesso": False, "mensagem": f"O produto '{produto.nome}' está sem preço ou indisponível no estoque."}), 409
        item.update(precos_para_venda(produto, tamanho['preco']))
    pedido.itens = json.dumps(itens_reservados)
    subtotal, _ = recalcular_total_pedido(pedido)
    if subtotal < VALOR_MINIMO_ATACADO and not current_user.pedido_sem_minimo:
        return jsonify({"sucesso": False, "mensagem": f"Para finalizar a compra, o pedido mínimo é de R$ {VALOR_MINIMO_ATACADO:,.2f}. Adicione mais produtos ao carrinho."})

    frete_tipo = normalizar_tipo_frete(
        dados.get('frete_tipo'),
        normalizar_tipo_frete(pedido.frete_tipo, 'Correios'),
    )
    frete_centavos = taxa_excursao_centavos(frete_tipo)

    observacao = dados.get('observacao', pedido.observacao or '')
    if not isinstance(observacao, str) or len(observacao) > 2000:
        return jsonify({"sucesso": False, "mensagem": "A observação deve ter no máximo 2000 caracteres."}), 400

    if pedido.status == 'ABANDONADO' and pedido.forma_pagamento != 'CARTAO_WHATSAPP':
        erro_estoque = reativar_pedido_abandonado(pedido, itens_reservados)
        if erro_estoque:
            return jsonify({"sucesso": False, "mensagem": erro_estoque}), 409

    pedido.frete_tipo = frete_tipo
    pedido.frete_estimado = frete_centavos / 100
    subtotal, total_pagamento = recalcular_total_pedido(pedido)
    pedido.observacao = observacao.strip() or None
    if current_user.cliente_especial:
        registro_idempotencia, resposta_repetida = reservar_idempotencia_checkout(
            idempotency_key,
            pedido,
        )
        if resposta_repetida:
            return resposta_repetida
        pedido.status = 'PAGO'
        pedido.forma_pagamento = 'FORA_DO_SITE'
        pedido.data_atualizacao = datetime.utcnow()
        pedido.ultima_atividade_cliente_em = pedido.data_atualizacao
        pedido.data_pagamento = pedido.data_atualizacao
        db.session.commit()
        return resposta_checkout_idempotente(registro_idempotencia, {
            "success": True,
            "pedido_id": pedido.id,
            "forma_pagamento": 'especial',
        })

    if metodo_pagamento == 'cartao':
        try:
            pedido.status = 'ABANDONADO'
            pedido.forma_pagamento = 'CARTAO_WHATSAPP'
            pedido.data_atualizacao = datetime.utcnow()
            pedido.ultima_atividade_cliente_em = pedido.data_atualizacao
            url_whatsapp = url_whatsapp_pedido_cartao(pedido)
            if not url_whatsapp:
                db.session.rollback()
                return jsonify({
                    'success': False,
                    'message': 'O WhatsApp da loja não está configurado para receber pedidos.',
                }), 503
            registro_idempotencia, resposta_repetida = reservar_idempotencia_checkout(
                idempotency_key,
                pedido,
            )
            if resposta_repetida:
                return resposta_repetida
            db.session.commit()
        except Exception:
            db.session.rollback()
            current_app.logger.exception('Erro ao salvar pedido para pagamento com cartão.')
            return jsonify({
                'success': False,
                'message': 'Erro interno ao salvar pedido.',
            }), 500

        return resposta_checkout_idempotente(registro_idempotencia, {
            "success": True,
            "pedido_id": pedido.id,
            "forma_pagamento": 'cartao',
            "url_whatsapp": url_whatsapp,
        })

    access_token = os.environ.get('MERCADO_PAGO_ACCESS_TOKEN') or current_app.config.get('MERCADO_PAGO_ACCESS_TOKEN', '')
    access_token = str(access_token or '').strip()
    if not access_token:
        return jsonify({"sucesso": False, "mensagem": "Mercado Pago não configurado. Defina MERCADO_PAGO_ACCESS_TOKEN para habilitar pagamentos."}), 503

    public_store_url = str(os.environ.get('PUBLIC_STORE_URL') or '').strip()
    if not public_store_url:
        public_store_url = str(current_app.config.get('PUBLIC_STORE_URL') or '').strip()
    public_store_url = public_store_url.rstrip('/')
    notification_url = None
    if public_store_url:
        if not public_store_url.startswith(('http://', 'https://')):
            public_store_url = f'https://{public_store_url.lstrip("/")}'
        parsed_store_url = urlparse(public_store_url)
        if parsed_store_url.scheme in {'http', 'https'} and parsed_store_url.hostname:
            host_local = parsed_store_url.hostname.casefold() in {
                'localhost', '127.0.0.1', '::1',
            }
            if not host_local and parsed_store_url.scheme != 'https':
                public_store_url = parsed_store_url._replace(scheme='https').geturl()
            notification_url = (
                public_store_url
                if parsed_store_url.path.rstrip('/').endswith('/api/mercadopago/webhook')
                else f'{public_store_url}/api/mercadopago/webhook'
            )
        else:
            current_app.logger.warning(
                'PUBLIC_STORE_URL inválida ao gerar Pix para o pedido %s; usando host da requisição.',
                pedido.id,
            )

    if not notification_url:
        forwarded_host = request.headers.get('X-Forwarded-Host', '').split(',', 1)[0].strip()
        request_host = forwarded_host or request.host
        parsed_host = urlparse(f'//{request_host}')
        if not parsed_host.hostname:
            request_host = request.host
            parsed_host = urlparse(f'//{request_host}')
        host_name = (parsed_host.hostname or '').casefold()
        host_local = host_name in {'localhost', '127.0.0.1', '::1'}
        if host_local:
            current_app.logger.warning(
                'Pix do pedido %s gerado sem notification_url: host local e PUBLIC_STORE_URL não configurada.',
                pedido.id,
            )
        else:
            forwarded_proto = request.headers.get('X-Forwarded-Proto', '').split(',', 1)[0].strip().lower()
            scheme = forwarded_proto if forwarded_proto in {'http', 'https'} else request.scheme
            if scheme != 'https':
                scheme = 'https'
            notification_url = f'{scheme}://{request_host}/api/mercadopago/webhook'

    registro_idempotencia, resposta_repetida = reservar_idempotencia_checkout(
        idempotency_key,
        pedido,
    )
    if resposta_repetida:
        return resposta_repetida
    pedido.status = 'PAGAMENTO'
    pedido.forma_pagamento = 'MERCADO_PAGO'
    pedido.data_atualizacao = datetime.utcnow()
    pedido.ultima_atividade_cliente_em = pedido.data_atualizacao
    pedido.pix_expira_em = pedido.data_atualizacao + timedelta(
        minutes=current_app.config['PIX_EXPIRACAO_MINUTOS']
    )
    pedido.pix_expirado_em = None
    pedido.pix_ativo = True
    pedido.ultima_atividade_cliente_em = pedido.data_atualizacao
    db.session.commit()

    email_pagador = current_user.email
    if not email_pagador or email_pagador.casefold().endswith('@clientes.leyly.local'):
        email_pagador = f'cliente{current_user.id}@leyly.com'
    payload_pagamento = {
        'transaction_amount': round(total_pagamento, 2),
        'description': f'Pedido Leyly #{pedido.id}',
        'payment_method_id': 'pix',
        'external_reference': str(pedido.id),
        'date_of_expiration': pedido.pix_expira_em.replace(tzinfo=FUSO_UTC).astimezone(
            FUSO_RECIFE
        ).isoformat(timespec='milliseconds'),
        'payer': {
            'email': email_pagador,
            'first_name': current_user.nome,
        },
    }
    if notification_url:
        payload_pagamento['notification_url'] = notification_url

    try:
        sdk_mercado_pago = mercadopago.SDK(access_token)
        resposta_mp = sdk_mercado_pago.payment().create(payload_pagamento)
    except requests.RequestException:
        return jsonify({"sucesso": False, "mensagem": "Não foi possível conectar ao Mercado Pago. Tente novamente."}), 502

    dados_mp = resposta_mp.get('response') or {}
    if resposta_mp.get('status') not in (200, 201):
        mensagem_mp = dados_mp.get('message') or dados_mp.get('error')
        return jsonify({"sucesso": False, "mensagem": mensagem_mp or "O Mercado Pago recusou a criação do pagamento PIX."}), 502

    payment_id = str(dados_mp.get('id') or '').strip()
    if not payment_id.isdecimal():
        current_app.logger.error(
            'Mercado Pago não retornou um payment_id válido para o pedido %s.',
            pedido.id,
        )
        return jsonify({
            "sucesso": False,
            "mensagem": "O Mercado Pago não retornou um identificador válido para o pagamento PIX.",
        }), 502

    pedido.payment_id = payment_id
    pedido.frete_estimado = frete_centavos / 100
    pedido.valor_total_pix = round(total_pagamento, 2)
    pedido.data_atualizacao = datetime.utcnow()
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception(
            'Falha ao persistir o payment_id e o total Pix do pedido %s.',
            pedido.id,
        )
        return jsonify({
            "sucesso": False,
            "mensagem": "Não foi possível salvar os dados do pagamento PIX.",
        }), 500

    dados_pix = (dados_mp.get('point_of_interaction') or {}).get('transaction_data') or {}
    codigo_pix = dados_pix.get('qr_code')
    imagem_pix = dados_pix.get('qr_code_base64')
    if not codigo_pix or not imagem_pix:
        return jsonify({"sucesso": False, "mensagem": "O Mercado Pago não retornou os dados do QR Code PIX."}), 502

    if pedido_prazo_pagamento_expirado(pedido):
        return jsonify({
            "sucesso": False,
            "mensagem": "Este pedido expirou durante a preparação do pagamento. Volte à loja para montar uma nova sacola.",
        }), 410

    return resposta_checkout_idempotente(registro_idempotencia, {
        "success": True,
        "sucesso": True,
        "forma_pagamento": 'pix',
        "pedido_id": pedido.id,
        "payment_id": dados_mp.get('id'),
        "qr_code": codigo_pix,
        "qr_code_base64": imagem_pix,
        "pix_ativo": True,
        "pix_expira_em": pedido.pix_expira_em.replace(tzinfo=FUSO_UTC).isoformat(),
        "pix_expiracao_segundos": max(
            0,
            int((pedido.pix_expira_em - datetime.utcnow()).total_seconds()),
        ),
    })


def dados_resumo_pedido(pedido):
    try:
        itens = json.loads(pedido.itens or '[]')
    except (TypeError, json.JSONDecodeError):
        current_app.logger.exception('Itens inválidos ao preparar o resumo do pedido %s.', pedido.id)
        raise ValueError('Não foi possível carregar os itens deste pedido.')
    if not isinstance(itens, list) or any(not isinstance(item, dict) for item in itens):
        current_app.logger.error('Formato inválido dos itens ao preparar o resumo do pedido %s.', pedido.id)
        raise ValueError('Não foi possível carregar os itens deste pedido.')

    ids_produtos = {
        int(item['id']) for item in itens
        if str(item.get('id', '')).isdigit()
    }
    produtos_por_id = {
        produto.id: produto
        for produto in Produto.query.filter(Produto.id.in_(ids_produtos)).all()
    } if ids_produtos else {}
    for item in itens:
        produto = produtos_por_id.get(int(item['id'])) if str(item.get('id', '')).isdigit() else None
        item['referencia'] = (
            produto.codigo if produto else item.get('referencia') or item.get('codigo') or '-'
        )

    try:
        subtotal, total = recalcular_total_pedido(pedido)
        frete = taxa_excursao_centavos(pedido.frete_tipo) / 100
    except (TypeError, ValueError, OverflowError):
        current_app.logger.exception('Valores inválidos ao preparar o resumo do pedido %s.', pedido.id)
        raise ValueError('Não foi possível calcular os valores deste pedido.')

    itens_resumo = [{
        **item,
        'total_linha': float(item.get('preco') or 0) * int(item.get('quantidade') or 0),
    } for item in itens]
    return itens_resumo, subtotal, frete, total


def mensagem_whatsapp_resumo_pedido(pedido, itens, subtotal, frete, total):
    forma_pagamento = {
        'MERCADO_PAGO': 'Pix',
        'CARTAO_WHATSAPP': 'Cartão',
        'FORA_DO_SITE': 'fora do site',
    }.get(pedido.forma_pagamento, pedido.forma_pagamento or 'não informada')
    nome_cliente = pedido.nome_cliente or (pedido.usuario.nome if pedido.usuario else None)
    identificacao_cliente = f' Sou {nome_cliente} e' if nome_cliente else ''

    linhas_itens = []
    for item in itens:
        produto = db.session.get(Produto, item.get('id'))
        referencia = produto.codigo if produto else item.get('referencia') or '-'
        linhas_itens.append(
            f"- {int(item.get('quantidade') or 0)}x {item.get('nome') or 'Produto'}"
            f" (Ref: {referencia or '-'})"
            f" - Cor: {item.get('cor') or 'Não informada'}"
            f" - Tam. {item.get('tamanho') or 'Não informado'}"
            f" - R$ {formatar_reais(item.get('preco'))} cada"
            f" (R$ {formatar_reais(float(item.get('preco') or 0) * int(item.get('quantidade') or 0))})"
        )

    if pedido.forma_pagamento == 'FORA_DO_SITE':
        linhas = [
            f'Olá!{identificacao_cliente} meu pedido Leyly #{pedido.id} foi registrado como pago fora do site.',
            'Pagamento: fora do site (cliente especial).',
            '',
            *linhas_itens,
            '',
            f'Subtotal: R$ {formatar_reais(subtotal)}',
        ]
    else:
        status_pagamento = f'Pagamento confirmado ({forma_pagamento})'
        linhas = [
            f'Olá!{identificacao_cliente} o pagamento do meu pedido Leyly #{pedido.id} foi confirmado.',
            f'Comprovante: pagamento aprovado pelo Mercado Pago.' if pedido.forma_pagamento == 'MERCADO_PAGO' else f'Pagamento confirmado no {forma_pagamento.lower()}.',
            '',
            *linhas_itens,
            '',
            f'Subtotal: R$ {formatar_reais(subtotal)}',
        ]
    if pedido.frete_tipo == 'Excursão':
        linhas.append(f'Excursão: R$ {formatar_reais(frete)}')
    else:
        linhas.append('Frete: a combinar (pago à parte)')
    if pedido.forma_pagamento == 'FORA_DO_SITE':
        linhas.extend([f'Total do pedido: R$ {formatar_reais(total)}', 'Status: pago fora do site'])
    else:
        linhas.extend([f'Total pago: R$ {formatar_reais(total)}', f'Status: {status_pagamento}'])
    if pedido.observacao:
        linhas.extend(['', f'Observação: {pedido.observacao}'])

    return chr(10).join(linhas)


def url_whatsapp_resumo_pedido(pedido, itens, subtotal, frete, total):
    url_loja = link_whatsapp_cliente(current_app.config.get('WHATSAPP_LOJA'))
    mensagem = mensagem_whatsapp_resumo_pedido(pedido, itens, subtotal, frete, total)
    if not url_loja or not mensagem:
        return None
    return f'{url_loja}?text={requests.utils.quote(mensagem)}'


def url_whatsapp_pedido_cartao(pedido):
    url_loja = link_whatsapp_cliente(current_app.config.get('WHATSAPP_LOJA'))
    if not url_loja:
        return None

    itens, subtotal, frete, total = dados_resumo_pedido(pedido)
    linhas_itens = [
        f"- {int(item.get('quantidade') or 0)}x {item.get('nome') or 'Produto'}"
        f" (Ref: {item.get('referencia') or '-'})"
        f" - Cor: {item.get('cor') or 'Não informada'}"
        f" - Tam. {item.get('tamanho') or 'Não informado'}"
        f" - R$ {formatar_reais(float(item.get('preco') or 0) * int(item.get('quantidade') or 0))}"
        for item in itens
    ]
    nome_cliente = pedido.usuario.nome if pedido.usuario else 'Cliente'
    linhas = [
        f'Olá! Sou {nome_cliente} e gostaria de finalizar o pedido Leyly #{pedido.id} no cartão de crédito.',
        '',
        *linhas_itens,
        '',
        f'Subtotal: R$ {formatar_reais(subtotal)}',
    ]
    if pedido.frete_tipo == 'Excursão':
        linhas.append(f'Excursão: R$ {formatar_reais(frete)}')
    else:
        linhas.append('Frete: a combinar (pago à parte)')
    linhas.extend([f'Total do pedido: R$ {formatar_reais(total)}', 'Status: aguardando pagamento com cartão'])
    if pedido.observacao:
        linhas.extend(['', f'Observação: {pedido.observacao}'])

    return f'{url_loja}?text={requests.utils.quote(chr(10).join(linhas))}'


@main_bp.route('/pedido/<int:pedido_id>/retorno')
@login_required
def pedido_retorno(pedido_id):
    pedido = db.session.get(Pedido, pedido_id)
    if not pedido or pedido.usuario_id != current_user.id:
        return jsonify({"sucesso": False, "mensagem": "Pedido não encontrado."}), 404
    expirar_pedidos_nao_pagos(pedido_id=pedido_id)
    pedido = db.session.get(Pedido, pedido_id)

    if (
        pedido.status in {'ABERTO', 'PAGAMENTO', 'ABANDONADO'}
        and pedido_prazo_pagamento_expirado(pedido)
        and not pedido.pix_ativo
    ):
        flash('Este link de pagamento expirou após 45 minutos sem atividade. Volte à loja para iniciar um novo pedido.')
        return redirect(url_for('main.index'))

    try:
        itens, subtotal, frete, total = dados_resumo_pedido(pedido)
    except ValueError as erro:
        return jsonify({"sucesso": False, "mensagem": str(erro)}), 500

    if pedido.forma_pagamento == 'CARTAO_WHATSAPP' and pedido.status in {'PAGAMENTO', 'ABANDONADO'}:
        url_whatsapp = url_whatsapp_pedido_cartao(pedido)
    elif pedido.status in STATUS_PEDIDOS_PAGOS:
        url_whatsapp = url_whatsapp_resumo_pedido(pedido, itens, subtotal, frete, total)
    else:
        url_whatsapp = None
    resposta = current_app.make_response(render_template(
        'pedido_retorno.html',
        pedido=pedido,
        itens=itens,
        subtotal=subtotal,
        frete=frete,
        total=total,
        url_whatsapp=url_whatsapp,
        abrir_whatsapp_automaticamente=request.args.get('abrir_whatsapp') == '1',
    ))
    resposta.headers['Cache-Control'] = 'no-store'
    return resposta


@main_bp.route('/api/pedidos/<int:pedido_id>/resumo')
@login_required
def api_resumo_pedido(pedido_id):
    pedido = db.session.get(Pedido, pedido_id)
    if not pedido or pedido.usuario_id != current_user.id:
        return jsonify({"sucesso": False, "mensagem": "Pedido não encontrado."}), 404
    expirar_pedidos_nao_pagos(pedido_id=pedido_id)
    pedido = db.session.get(Pedido, pedido_id)

    status = (
        'EXPIRADO'
        if (
            pedido.status in {'ABERTO', 'PAGAMENTO', 'ABANDONADO'}
            and pedido_prazo_pagamento_expirado(pedido)
            and not pedido.pix_ativo
        )
        else pedido.status
    )
    pagamento_confirmado = pedido.status in STATUS_PEDIDOS_PAGOS
    cartao_aguardando = (
        pedido.forma_pagamento == 'CARTAO_WHATSAPP'
        and pedido.status in {'PAGAMENTO', 'ABANDONADO'}
    )
    if not pagamento_confirmado and not cartao_aguardando:
        resposta = jsonify({
            'sucesso': True,
            'status': status,
            'url_whatsapp': None,
            'pix_ativo': pedido.pix_ativo,
            'pix_expira_em': (
                pedido.pix_expira_em.replace(tzinfo=FUSO_UTC).isoformat()
                if pedido.pix_expira_em else None
            ),
        })
        resposta.headers['Cache-Control'] = 'no-store'
        return resposta

    try:
        itens, subtotal, frete, total = dados_resumo_pedido(pedido)
    except ValueError as erro:
        return jsonify({"sucesso": False, "mensagem": str(erro)}), 500

    if cartao_aguardando:
        url_whatsapp = url_whatsapp_pedido_cartao(pedido)
    elif pedido.status in STATUS_PEDIDOS_PAGOS:
        url_whatsapp = url_whatsapp_resumo_pedido(pedido, itens, subtotal, frete, total)
    else:
        url_whatsapp = None
    resposta_dados = {
        'sucesso': True,
        'status': status,
        'url_whatsapp': url_whatsapp,
        'pix_ativo': pedido.pix_ativo,
        'pix_expira_em': (
            pedido.pix_expira_em.replace(tzinfo=FUSO_UTC).isoformat()
            if pedido.pix_expira_em else None
        ),
    }
    if pedido.status in STATUS_PEDIDOS_PAGOS:
        mensagem_whatsapp = mensagem_whatsapp_resumo_pedido(pedido, itens, subtotal, frete, total)
        numero_whatsapp = link_whatsapp_cliente(current_app.config.get('WHATSAPP_LOJA'))
        numero_whatsapp = numero_whatsapp.rsplit('/', 1)[-1] if numero_whatsapp else None
        resposta_dados.update({
            'pagamento_confirmado': True,
            'resumo': {
                'numero_pedido': pedido.id,
                'nome_cliente': pedido.nome_cliente or (pedido.usuario.nome if pedido.usuario else None),
                'itens': [{
                    'descricao': item.get('nome') or 'Produto',
                    'referencia': item.get('referencia') or item.get('codigo') or '-',
                    'cor': item.get('cor') or 'Não informada',
                    'tamanho': item.get('tamanho') or 'Não informado',
                    'quantidade': int(item.get('quantidade') or 0),
                    'valor_unitario': float(item.get('preco') or 0),
                    'subtotal': float(item.get('total_linha') or 0),
                } for item in itens],
                'subtotal': subtotal,
                'frete': frete,
                'tipo_frete': pedido.frete_tipo or 'Outro',
                'frete_incluido': pedido.frete_tipo == 'Excursão',
                'desconto': 0,
                'total': total,
                'forma_pagamento': {
                    'MERCADO_PAGO': 'Pix',
                    'CARTAO_WHATSAPP': 'Cartão',
                    'FORA_DO_SITE': 'Fora do site',
                }.get(pedido.forma_pagamento, pedido.forma_pagamento),
                'mensagem_whatsapp': mensagem_whatsapp,
                'numero_whatsapp': numero_whatsapp,
            },
        })
    resposta = jsonify(resposta_dados)
    resposta.headers['Cache-Control'] = 'no-store'
    return resposta


def confirmar_pagamento_mercadopago(pagamento, payment_id):
    if not isinstance(pagamento, dict):
        current_app.logger.error(
            'Resposta inválida ao validar o payment_id %s no Mercado Pago.',
            payment_id,
        )
        return False
    if pagamento.get('status') != 'approved' or pagamento.get('currency_id') != 'BRL':
        return False

    referencia_externa = str(pagamento.get('external_reference') or '').strip()
    pedido = Pedido.query.filter_by(payment_id=payment_id).with_for_update().populate_existing().first()
    if pedido and referencia_externa.isdecimal() and int(referencia_externa) != pedido.id:
        current_app.logger.error(
            'Referência externa %s não corresponde ao pedido %s do payment_id %s.',
            referencia_externa,
            pedido.id,
            payment_id,
        )
        return False
    if pedido is None and referencia_externa.isdecimal():
        pedido = db.session.get(Pedido, int(referencia_externa))
    if not pedido:
        current_app.logger.warning(
            'Pagamento aprovado %s não corresponde a nenhum pedido.',
            payment_id,
        )
        return False
    if pedido.payment_id and pedido.payment_id != payment_id:
        current_app.logger.error(
            'Pagamento aprovado %s não corresponde ao payment_id atual do pedido %s.',
            payment_id,
            pedido.id,
        )
        return False
    if pedido.status in STATUS_PEDIDOS_PAGOS:
        return True
    if pedido.status not in {'ABERTO', 'PAGAMENTO', 'PENDENTE', 'EXPIRADO', 'CANCELADO'}:
        current_app.logger.warning(
            'Pagamento aprovado %s ignorado: pedido %s está em %s.',
            payment_id,
            pedido.id,
            pedido.status,
        )
        return False

    try:
        valor_pago_centavos = round(float(pagamento.get('transaction_amount')) * 100)
        if pedido.valor_total_pix is not None:
            valores_esperados = {round(float(pedido.valor_total_pix) * 100)}
        else:
            itens_pedido = json.loads(pedido.itens or '[]')
            subtotal_centavos = sum(
                round(float(item['preco']) * 100) * int(item['quantidade'])
                for item in itens_pedido
            )
            if pedido.frete_tipo == 'Excursão':
                valores_esperados = {
                    subtotal_centavos + taxa_excursao_centavos(pedido.frete_tipo)
                }
            elif pedido.frete_tipo == 'Correios':
                frete_centavos = round(float(pedido.frete_estimado or 0) * 100)
                valores_esperados = {subtotal_centavos, subtotal_centavos + frete_centavos}
            else:
                valores_esperados = {subtotal_centavos}
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, json.JSONDecodeError):
        current_app.logger.exception(
            'Não foi possível validar o valor do pagamento %s para o pedido %s.',
            payment_id,
            pedido.id,
        )
        return False

    if valor_pago_centavos not in valores_esperados:
        current_app.logger.error(
            'Valor do pagamento %s diverge do pedido %s (recebido=%s, esperado=%s centavos).',
            payment_id,
            pedido.id,
            valor_pago_centavos,
            sorted(valores_esperados),
        )
        return False

    if pedido.status == 'EXPIRADO' and pedido.pix_expirado_em is not None:
        try:
            with db.session.begin_nested():
                itens_expirados = json.loads(pedido.itens or '[]')
                if not isinstance(itens_expirados, list):
                    raise ValueError(f'Itens inválidos no pedido Pix {pedido.id}.')
                for item in itens_expirados:
                    if not isinstance(item, dict):
                        raise ValueError(f'Item inválido no pedido Pix {pedido.id}.')
                    produto = db.session.get(Produto, item.get('id'))
                    if not produto:
                        raise ValueError(
                            f"Produto {item.get('id')} não encontrado no pedido Pix {pedido.id}."
                        )
                    resultado = atualizar_estoque_variante(
                        produto,
                        item.get('cor'),
                        item.get('tamanho'),
                        -int(item.get('quantidade') or 0),
                        origem='PEDIDO',
                        motivo='Reserva refeita após confirmação tardia do Pix',
                        pedido_id=pedido.id,
                        usuario_id=pedido.usuario_id,
                    )
                    if resultado is None:
                        raise ValueError(
                            f"Variação indisponível no pedido Pix {pedido.id} "
                            f"({item.get('cor')}, {item.get('tamanho')})."
                        )
        except Exception:
            current_app.logger.exception(
                'Não foi possível refazer a reserva de estoque do pedido Pix %s '
                'aprovado após expiração; o pagamento será confirmado.',
                pedido.id,
            )

    agora = datetime.utcnow()
    pedido.payment_id = payment_id
    pedido.status = 'PAGO'
    pedido.forma_pagamento = 'MERCADO_PAGO'
    pedido.pix_ativo = False
    pedido.data_atualizacao = agora
    pedido.data_pagamento = agora
    garantir_numero_separacao(pedido)
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception(
            'Falha ao salvar a confirmação do pagamento %s para o pedido %s.',
            payment_id,
            pedido.id,
        )
        return False

    current_app.logger.info(
        'Pagamento Mercado Pago %s confirmado para o pedido %s.',
        payment_id,
        pedido.id,
    )
    return True


def consultar_pagamento_mercadopago(payment_id):
    access_token = os.environ.get('MERCADO_PAGO_ACCESS_TOKEN') or current_app.config.get(
        'MERCADO_PAGO_ACCESS_TOKEN', ''
    )
    access_token = str(access_token or '').strip()
    if not access_token:
        raise RuntimeError('Mercado Pago não configurado.')
    return requests.get(
        f'https://api.mercadopago.com/v1/payments/{payment_id}',
        headers={'Authorization': f'Bearer {access_token}'},
        timeout=5,
    )


@main_bp.route('/api/admin/pedidos/<int:pedido_id>/verificar-pagamento', methods=['POST'])
@role_required('admin', 'vendedora')
def api_admin_verificar_pagamento_pedido(pedido_id):
    pedido = db.session.get(Pedido, pedido_id)
    if not pedido:
        return jsonify({"sucesso": False, "mensagem": "Pedido não encontrado."}), 404
    if pedido.status in STATUS_PEDIDOS_PAGOS:
        return jsonify({"sucesso": True, "aprovado": True, "status": pedido.status})
    if pedido.forma_pagamento != 'MERCADO_PAGO' or not pedido.payment_id:
        return jsonify({
            "sucesso": False,
            "mensagem": "Este pedido não possui um pagamento Pix do Mercado Pago para verificar.",
        }), 409

    try:
        resposta_mp = consultar_pagamento_mercadopago(pedido.payment_id)
    except (requests.RequestException, RuntimeError):
        current_app.logger.exception(
            'Falha ao consultar o pagamento %s do pedido %s pelo painel administrativo.',
            pedido.payment_id,
            pedido.id,
        )
        return jsonify({"sucesso": False, "mensagem": "Não foi possível consultar o Mercado Pago agora."}), 502
    if resposta_mp.status_code != 200:
        current_app.logger.error(
            'Mercado Pago retornou HTTP %s ao verificar o pagamento %s do pedido %s.',
            resposta_mp.status_code,
            pedido.payment_id,
            pedido.id,
        )
        return jsonify({"sucesso": False, "mensagem": "Não foi possível validar o pagamento no Mercado Pago."}), 502
    try:
        pagamento = resposta_mp.json()
    except ValueError:
        current_app.logger.exception(
            'Resposta inválida do Mercado Pago ao verificar o pagamento %s do pedido %s.',
            pedido.payment_id,
            pedido.id,
        )
        return jsonify({"sucesso": False, "mensagem": "O Mercado Pago retornou uma resposta inválida."}), 502

    aprovado = confirmar_pagamento_mercadopago(pagamento, pedido.payment_id)
    pedido_atualizado = db.session.get(Pedido, pedido_id)
    return jsonify({
        "sucesso": True,
        "aprovado": aprovado,
        "status": pedido_atualizado.status if pedido_atualizado else pedido.status,
        "mensagem": (
            "Pagamento confirmado. O pedido foi movido para Pago."
            if aprovado else "Pagamento ainda não aprovado pelo Mercado Pago."
        ),
    })


@main_bp.route('/api/mercadopago/webhook', methods=['POST', 'GET'])
def webhook_mercadopago():
    dados = request.get_json(silent=True)
    if not isinstance(dados, dict):
        dados = {}
    dados_pagamento = dados.get('data') if isinstance(dados.get('data'), dict) else {}
    tipo_notificacao = (
        request.values.get('type')
        or request.values.get('topic')
        or dados.get('type')
        or dados.get('topic')
    )
    payment_id = (
        request.values.get('data.id')
        or request.values.get('id')
        or dados_pagamento.get('id')
        or dados.get('id')
    )
    payment_id = str(payment_id or '').strip()
    current_app.logger.info(
        'Webhook Mercado Pago recebido: tipo=%s payment_id=%s.',
        tipo_notificacao or 'não informado',
        payment_id or 'não informado',
    )
    if tipo_notificacao and str(tipo_notificacao).casefold() != 'payment':
        current_app.logger.info(
            'Webhook Mercado Pago ignorado por tipo não relacionado a pagamento: %s.',
            tipo_notificacao,
        )
        return jsonify({"status": "received"}), 200
    if not payment_id.isdecimal():
        current_app.logger.warning('Webhook Mercado Pago ignorado: payment_id ausente ou inválido.')
        return jsonify({"status": "received"}), 200

    try:
        resposta_mp = consultar_pagamento_mercadopago(payment_id)
    except (requests.RequestException, RuntimeError):
        current_app.logger.exception(
            'Erro ao consultar o payment_id %s recebido pelo webhook.',
            payment_id,
        )
        return jsonify({"status": "received"}), 200
    if resposta_mp.status_code != 200:
        current_app.logger.error(
            'Mercado Pago retornou HTTP %s ao consultar o payment_id %s pelo webhook.',
            resposta_mp.status_code,
            payment_id,
        )
        return jsonify({"status": "received"}), 200
    try:
        pagamento = resposta_mp.json()
    except ValueError:
        current_app.logger.exception(
            'Resposta inválida do Mercado Pago para o payment_id %s recebido pelo webhook.',
            payment_id,
        )
        return jsonify({"status": "received"}), 200

    try:
        confirmar_pagamento_mercadopago(pagamento, payment_id)
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception(
            'Erro de banco de dados ao processar o payment_id %s recebido pelo webhook.',
            payment_id,
        )
    current_app.logger.info(
        'Webhook Mercado Pago processado: payment_id=%s status=%s.',
        payment_id,
        pagamento.get('status') if isinstance(pagamento, dict) else 'resposta inválida',
    )
    return jsonify({"status": "received"}), 200