from app import db
from flask_login import UserMixin
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from sqlalchemy import Boolean
import json


TAXA_EXCURSAO = Decimal('10.00')


def taxa_excursao_centavos(frete_tipo):
    return int(TAXA_EXCURSAO * 100) if frete_tipo == 'Excursão' else 0


def preco_com_acrescimo(preco):
    valor = Decimal(str(preco or 0)) * Decimal('1.01')
    return float(valor.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))


def preco_final_com_desconto(preco_base, tipo, valor):
    preco_original = Decimal(str(preco_com_acrescimo(preco_base)))
    try:
        desconto = Decimal(str(valor))
    except (InvalidOperation, TypeError, ValueError):
        return float(preco_original)
    if not desconto.is_finite() or desconto <= 0:
        return float(preco_original)
    if tipo == 'percentual':
        preco_final = preco_original * (Decimal('1') - desconto / Decimal('100'))
    elif tipo == 'valor':
        preco_final = preco_original - desconto
    else:
        return float(preco_original)
    return float(max(Decimal('0'), preco_final).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))


def recalcular_total_pedido(pedido, itens=None):
    persistir_subtotal = itens is None
    if itens is None:
        try:
            itens = json.loads(pedido.itens or '[]')
        except (TypeError, json.JSONDecodeError) as erro:
            raise ValueError('Não foi possível carregar os itens deste pedido.') from erro
    if not isinstance(itens, list) or any(not isinstance(item, dict) for item in itens):
        raise ValueError('Não foi possível carregar os itens deste pedido.')

    subtotal_centavos = 0
    try:
        for item in itens:
            quantidade = int(item.get('quantidade') or 0)
            if quantidade < 0:
                raise ValueError('A quantidade de um item do pedido é inválida.')
            if quantidade == 0:
                continue
            preco = Decimal(str(item.get('preco') or 0))
            if not preco.is_finite() or preco < 0:
                raise ValueError('O preço de um item do pedido é inválido.')
            preco_centavos = int(
                (preco * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP)
            )
            subtotal_centavos += preco_centavos * quantidade

        subtotal = Decimal(subtotal_centavos) / 100
        total_centavos = subtotal_centavos + taxa_excursao_centavos(
            getattr(pedido, 'frete_tipo', None)
        )
    except (InvalidOperation, TypeError, ValueError, OverflowError) as erro:
        raise ValueError('Não foi possível calcular os valores deste pedido.') from erro

    if pedido is not None and persistir_subtotal:
        pedido.valor_total = float(subtotal)
    return float(subtotal), total_centavos / 100


class Produto(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    codigo = db.Column(db.String(50), nullable=True)
    nome = db.Column(db.String(100), nullable=False)
    preco = db.Column(db.Float, nullable=False)
    preco_p = db.Column(db.Float, nullable=True)
    preco_m = db.Column(db.Float, nullable=True)
    preco_g = db.Column(db.Float, nullable=True)
    preco_gg = db.Column(db.Float, nullable=True)
    grade = db.Column(db.Text, nullable=True)
    cores = db.Column(db.Text, nullable=True)
    variantes = db.Column(db.Text, nullable=True)
    promocao = db.Column(Boolean, default=False, nullable=False)
    desconto_tipo = db.Column(db.String(20), nullable=True)
    desconto_valor = db.Column(db.Float, nullable=True)
    ativo = db.Column(Boolean, default=True, nullable=False)
    comprimento_cm = db.Column(db.Float, nullable=True)
    largura_cm = db.Column(db.Float, nullable=True)
    altura_cm = db.Column(db.Float, nullable=True)
    peso_gramas = db.Column(db.Integer, nullable=True)
    categoria = db.Column(db.String(60), nullable=True)
    etiqueta = db.Column(db.String(50), nullable=False)
    imagem_url = db.Column(db.String(200), nullable=False)
    
    estoque_p = db.Column(db.Integer, default=0, nullable=False)
    estoque_m = db.Column(db.Integer, default=0, nullable=False)
    estoque_g = db.Column(db.Integer, default=0, nullable=False)
    estoque_gg = db.Column(db.Integer, default=0, nullable=False)
    imagens = db.relationship('ProdutoImagem', backref='produto', cascade='all, delete-orphan', order_by='ProdutoImagem.ordem', lazy=True)

    @property
    def grade_config(self):
        if self.grade:
            try:
                return json.loads(self.grade)
            except (TypeError, json.JSONDecodeError):
                pass
        return [
            {'nome': tamanho, 'estoque': getattr(self, f'estoque_{tamanho.lower()}'), 'preco': getattr(self, f'preco_{tamanho.lower()}') or self.preco}
            for tamanho in ('P', 'M', 'G', 'GG')
        ]

    @property
    def desconto_ativo(self):
        try:
            valor = Decimal(str(self.desconto_valor))
        except (InvalidOperation, TypeError, ValueError):
            return False
        return (
            self.desconto_tipo in {'percentual', 'valor'}
            and valor.is_finite()
            and valor > 0
        )

    @property
    def em_promocao(self):
        return self.promocao or self.desconto_ativo

    def preco_com_desconto(self, preco_base):
        if not self.desconto_ativo:
            return preco_com_acrescimo(preco_base)
        return preco_final_com_desconto(preco_base, self.desconto_tipo, self.desconto_valor)

    @property
    def preco_minimo_original(self):
        precos = [
            preco_com_acrescimo(float(tamanho.get('preco') or self.preco or 0))
            for variante in self.variantes_config
            for tamanho in variante.get('tamanhos', [])
        ]
        return min((preco for preco in precos if preco > 0), default=0)

    @property
    def preco_minimo(self):
        precos = [
            self.preco_com_desconto(float(tamanho.get('preco') or self.preco or 0))
            for variante in self.variantes_config
            for tamanho in variante.get('tamanhos', [])
        ]
        return min((preco for preco in precos if preco > 0), default=0)

    @property
    def cores_config(self):
        if not self.cores:
            return []
        try:
            return json.loads(self.cores)
        except (TypeError, json.JSONDecodeError):
            return []

    @property
    def variantes_config(self):
        if self.variantes:
            try:
                return json.loads(self.variantes)
            except (TypeError, json.JSONDecodeError):
                pass
        return [{'cor': None, 'tamanhos': self.grade_config}]

class ProdutoImagem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    produto_id = db.Column(db.Integer, db.ForeignKey('produto.id'), nullable=False, index=True)
    imagem_url = db.Column(db.String(200), nullable=False)
    ordem = db.Column(db.Integer, nullable=False, default=0)

class ImagemSite(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    chave = db.Column(db.String(80), unique=True, nullable=False)
    nome = db.Column(db.String(120), nullable=False)
    imagem_url = db.Column(db.String(200), nullable=False)

class ConfiguracaoLoja(db.Model):
    chave = db.Column(db.String(80), primary_key=True)
    valor = db.Column(Boolean, nullable=False, default=True)

class ImportacaoEstoque(db.Model):
    chave = db.Column(db.String(100), primary_key=True)
    executada_em = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

class Usuario(db.Model, UserMixin):
    id = db.Column(db.Integer, primary_key=True)
    nome = db.Column(db.String(100), nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    senha = db.Column(db.String(200), nullable=False)
    whatsapp = db.Column(db.String(20), nullable=True)
    google_sub = db.Column(db.String(255), unique=True, nullable=True)
    onesignal_subscription_id = db.Column(db.String(255), nullable=True)
    cliente_especial = db.Column(Boolean, default=False, nullable=False)
    pedido_sem_minimo = db.Column(Boolean, default=False, nullable=False)

class Admin(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(120), unique=True, nullable=False)
    senha = db.Column(db.String(200), nullable=False)
    tipo_acesso = db.Column(db.String(20), nullable=False, default='admin')

class Pedido(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    numero_separacao = db.Column(db.Integer, unique=True, nullable=True)
    usuario_id = db.Column(db.Integer, db.ForeignKey('usuario.id'), nullable=False)
    criado_em = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    nome_cliente = db.Column(db.String(100), nullable=True)
    observacao = db.Column(db.Text, nullable=True)
    status = db.Column(db.String(50), default='ABERTO')
    forma_pagamento = db.Column(db.String(50), default='MERCADO_PAGO', nullable=False)
    itens = db.Column(db.Text, default='[]')
    valor_total = db.Column(db.Float, default=0.0)
    frete_estimado = db.Column(db.Float, default=0.0, nullable=False)
    frete_tipo = db.Column(db.String(100), default='Não selecionado')
    endereco = db.Column(db.String(255), nullable=True)
    superfrete_order_id = db.Column(db.String(100), nullable=True)
    superfrete_tracking = db.Column(db.String(50), nullable=True)
    ultima_atividade_cliente_em = db.Column(db.DateTime, default=datetime.utcnow, nullable=True)
    data_atualizacao = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    data_pagamento = db.Column(db.DateTime, nullable=True)
    lembrete_enviado = db.Column(Boolean, default=False, nullable=False)
    payment_id = db.Column(db.String(100), nullable=True, index=True)
    valor_total_pix = db.Column(db.Float, nullable=True)
    pix_ativo = db.Column(Boolean, default=False, nullable=False)
    pix_expira_em = db.Column(db.DateTime, nullable=True)
    pix_expirado_em = db.Column(db.DateTime, nullable=True)

    usuario = db.relationship('Usuario', backref=db.backref('pedidos', lazy=True))

class CarrinhoVisitante(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    session_token_hash = db.Column(db.String(64), unique=True, nullable=False, index=True)
    pedido_id = db.Column(db.Integer, db.ForeignKey('pedido.id', ondelete='SET NULL'), nullable=True, index=True)
    nome_cliente = db.Column(db.String(100), nullable=True)
    whatsapp = db.Column(db.String(20), nullable=True)
    status = db.Column(db.String(30), default='ABERTO', nullable=False)
    itens = db.Column(db.Text, default='[]', nullable=False)
    valor_total = db.Column(db.Float, default=0.0, nullable=False)
    frete_estimado = db.Column(db.Float, default=0.0, nullable=False)
    frete_tipo = db.Column(db.String(100), default='Não selecionado', nullable=False)
    criado_em = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    ultima_atividade_cliente_em = db.Column(db.DateTime, default=datetime.utcnow, nullable=True)
    data_atualizacao = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

class CheckoutIdempotencia(db.Model):
    idempotency_key = db.Column(db.String(100), primary_key=True)
    usuario_id = db.Column(db.Integer, db.ForeignKey('usuario.id'), nullable=False, index=True)
    pedido_id = db.Column(db.Integer, db.ForeignKey('pedido.id', ondelete='CASCADE'), nullable=False, index=True)
    resposta_json = db.Column(db.Text, nullable=True)
    resposta_status = db.Column(db.Integer, nullable=True)
    criado_em = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

class EstoqueMovimento(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    produto_id = db.Column(db.Integer, db.ForeignKey('produto.id'), nullable=False, index=True)
    pedido_id = db.Column(db.Integer, db.ForeignKey('pedido.id'), nullable=True, index=True)
    usuario_id = db.Column(db.Integer, db.ForeignKey('usuario.id'), nullable=True, index=True)
    cor = db.Column(db.String(80), nullable=False, default='GERAL')
    tamanho = db.Column(db.String(50), nullable=False, default='GERAL')
    quantidade = db.Column(db.Integer, nullable=False, default=0)
    tipo = db.Column(db.String(20), nullable=False, default='ENTRADA')
    origem = db.Column(db.String(30), nullable=False, default='PEDIDO')
    motivo = db.Column(db.String(200), nullable=True)
    data_movimento = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    descricao = db.Column(db.String(255), nullable=True)
    usuario = db.Column(db.String(120), nullable=True)
    estoque_anterior = db.Column(db.Integer, nullable=True)
    qtde_alterada = db.Column(db.Integer, nullable=True)
    estoque_novo = db.Column(db.Integer, nullable=True)
    data_criacao = db.Column(db.DateTime, default=datetime.utcnow, nullable=True)

    produto = db.relationship('Produto', backref=db.backref('movimentos_estoque', lazy=True))
    pedido = db.relationship('Pedido', backref=db.backref('movimentos_estoque', lazy=True))
    usuario_rel = db.relationship('Usuario', backref=db.backref('movimentos_estoque', lazy=True))

class Visita(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    data_visita = db.Column(db.DateTime, default=datetime.utcnow)
    ip = db.Column(db.String(50), nullable=True)