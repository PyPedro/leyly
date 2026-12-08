import json
import sys
from collections import OrderedDict
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Flask
from PIL import Image, ImageSequence
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError
from werkzeug.datastructures import FileStorage

from app import configurar_diretorio_uploads, create_app, db, validar_disco_persistente_uploads
from app.models import EstoqueMovimento, ImagemSite, ImportacaoEstoque, Pedido, Produto, ProdutoImagem, Usuario
from scripts import importar_estoque
from scripts.importar_estoque import criar_produto_sem_cadastro, ler_inventario, planejar_importacao
from app.routes import categoria_por_nome, chave_cor, cor_para_hex, imagem_disponivel, imagem_hero_otimizada, link_whatsapp_cliente, nome_cor, peso_total_carrinho, validar_arquivos_imagem, variantes_com_cor_hex


def test_imagem_hero_prefere_webp_otimizado():
    raiz_estatica = Path(__file__).resolve().parents[1] / 'app' / 'static'
    app = Flask(__name__, static_folder=str(raiz_estatica))

    with app.app_context():
        assert imagem_hero_otimizada('img/banner_hero1.jpeg') == 'img/banner_hero1.hero.webp'


def test_homepage_precarrega_apenas_o_primeiro_banner(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABASE_URL', f'sqlite:///{(tmp_path / "homepage.sqlite").as_posix()}')
    app = create_app()

    resposta = app.test_client().get('/')

    assert resposta.status_code == 200
    html = resposta.get_data(as_text=True)
    assert 'rel="preload" as="image" href="/static/img/banner_hero1.hero.webp" fetchpriority="high"' in html
    assert '<div class="hero-slide" data-hero-image="/static/img/banner_macaquinho.jpeg" aria-hidden="true"></div>' in html


def test_health_nao_consulta_o_banco(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    with app.app_context():
        engine = db.engine

    def falhar_se_consultar_banco(*args, **kwargs):
        raise AssertionError('A rota /health não deve executar consultas SQL.')

    event.listen(engine, 'before_cursor_execute', falhar_se_consultar_banco)
    try:
        resposta = app.test_client().get('/health')
    finally:
        event.remove(engine, 'before_cursor_execute', falhar_se_consultar_banco)

    assert resposta.status_code == 200
    assert resposta.get_json() == {'status': 'ok'}


def test_api_vitrine_carrega_catalogo_em_paginas(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    with app.app_context():
        db.session.add_all([
            Produto(
                codigo=f'PAG-{indice:02}',
                nome=f'Produto paginado {indice:02}',
                preco=100,
                etiqueta='TESTE',
                imagem_url='',
            )
            for indice in range(17)
        ])
        db.session.commit()

    with app.test_client() as client:
        primeira_pagina = client.get('/api/vitrine/produtos?page=1').get_json()
        segunda_pagina = client.get('/api/vitrine/produtos?page=2').get_json()

    assert primeira_pagina['has_next'] is True
    assert primeira_pagina['next_page'] == 2
    assert primeira_pagina['html'].count('class="product-card"') == 16
    assert 'page=2#loja' in primeira_pagina['pagination_html']
    assert segunda_pagina['has_next'] is False
    assert segunda_pagina['html'].count('class="product-card"') == 1
    assert 'aria-current="page">2</span>' in segunda_pagina['pagination_html']


def test_migracao_frete_estimado_preserva_pedidos_existentes(tmp_path, monkeypatch):
    caminho_banco = tmp_path / 'render.sqlite'
    monkeypatch.setenv('DATABASE_URL', f'sqlite:///{caminho_banco.as_posix()}')
    app = create_app()
    itens = json.dumps([{'id': 999, 'nome': 'Produto', 'preco': 100, 'quantidade': 4}])

    with app.app_context():
        usuario = Usuario(nome='Cliente Render', email='render@leyly.com', senha='hash')
        db.session.add(usuario)
        db.session.flush()
        pedido = Pedido(
            usuario_id=usuario.id,
            status='PAGO',
            itens=itens,
            valor_total=415,
            frete_tipo='Correios',
        )
        db.session.add(pedido)
        db.session.commit()
        pedido_id = pedido.id
        db.session.execute(text('ALTER TABLE pedido DROP COLUMN frete_estimado'))
        db.session.commit()
        db.session.remove()
        db.engine.dispose()

    app_migrado = create_app()
    with app_migrado.app_context():
        pedido_migrado = db.session.get(Pedido, pedido_id)
        assert pedido_migrado is not None
        assert pedido_migrado.status == 'PAGO'
        assert json.loads(pedido_migrado.itens) == json.loads(itens)
        assert pedido_migrado.valor_total == 400
        assert pedido_migrado.frete_estimado == 15


def test_migracao_data_pagamento_preserva_data_dos_pedidos_pagos(tmp_path, monkeypatch):
    caminho_banco = tmp_path / 'pagamentos.sqlite'
    monkeypatch.setenv('DATABASE_URL', f'sqlite:///{caminho_banco.as_posix()}')
    app = create_app()

    with app.app_context():
        usuario = Usuario(nome='Cliente legado', email='pagamento@leyly.com', senha='hash')
        db.session.add(usuario)
        db.session.flush()
        pedido = Pedido(usuario_id=usuario.id, status='PAGO', itens='[]', valor_total=400)
        db.session.add(pedido)
        db.session.commit()
        pedido_id = pedido.id
        data_atualizacao = pedido.data_atualizacao
        db.session.execute(text('ALTER TABLE pedido DROP COLUMN data_pagamento'))
        db.session.commit()
        db.session.remove()
        db.engine.dispose()

    app_migrado = create_app()
    with app_migrado.app_context():
        pedido_migrado = db.session.get(Pedido, pedido_id)
        assert pedido_migrado is not None
        assert pedido_migrado.data_pagamento == data_atualizacao


def test_migracao_pedido_sem_minimo_adiciona_permissao_a_usuarios_existentes(tmp_path, monkeypatch):
    caminho_banco = tmp_path / 'usuarios.sqlite'
    monkeypatch.setenv('DATABASE_URL', f'sqlite:///{caminho_banco.as_posix()}')
    app = create_app()
    with app.app_context():
        usuario = Usuario(nome='Cliente legado', email='legado@leyly.com', senha='hash')
        db.session.add(usuario)
        db.session.commit()
        usuario_id = usuario.id
        db.session.execute(text('ALTER TABLE usuario DROP COLUMN pedido_sem_minimo'))
        db.session.commit()
        db.session.remove()
        db.engine.dispose()

    app_migrado = create_app()
    with app_migrado.app_context():
        usuario_migrado = db.session.get(Usuario, usuario_id)
        assert usuario_migrado is not None
        assert usuario_migrado.pedido_sem_minimo is False


def test_render_recusa_sqlite_para_preservar_pedidos(monkeypatch, tmp_path):
    monkeypatch.setenv('RENDER', 'true')
    monkeypatch.setenv('SECRET_KEY', 'teste')
    monkeypatch.setenv('DATABASE_URL', f'sqlite:///{(tmp_path / "render.sqlite").as_posix()}')

    with pytest.raises(RuntimeError, match='PostgreSQL persistente'):
        create_app()


@pytest.mark.parametrize(('nome', 'categoria'), [
    ('Acessório para treino', 'acessorios'),
    ('Blusa frente única', 'blusas-casacos'),
    ('Calça cintura alta', 'calca'),
    ('Conj calça e top estampado', 'conjunto-calca-top-estampado'),
    ('Conj calça e top', 'conjunto-calca-top-liso'),
    ('Calça e top estampados', 'conjunto-calca-top-estampado'),
    ('Short e top', 'short-top'),
    ('Conj short e top e tiara', 'short-top'),
    ('Linha premium fitness', 'linha-premium'),
    ('Macacão gola alta', 'macacao'),
    ('Macaquinho c regulagem', 'macaquinho'),
    ('Short com bolso', 'short'),
    ('Conj short saia e top e tiara', 'short-saia'),
    ('Top cruzado', 'top'),
    ('Vestido esportivo', 'vestido-fitness'),
])
def test_categoria_por_nome_usa_novas_categorias(nome, categoria):
    assert categoria_por_nome(nome) == categoria


@pytest.mark.parametrize(('numero', 'url'), [
    ('81991189059', 'https://wa.me/5581991189059'),
    ('+55 (66) 99235-5730', 'https://wa.me/5566992355730'),
    ('telefone inválido', None),
    ('', None),
])
def test_link_whatsapp_cliente_normaliza_numero_br(numero, url):
    assert link_whatsapp_cliente(numero) == url


def test_api_admin_usuarios_inclui_link_para_conversa_whatsapp(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    with app.app_context():
        usuario = Usuario(nome='Cliente WhatsApp', email='whatsapp@leyly.com', senha='hash', whatsapp='81991189059')
        db.session.add(usuario)
        db.session.commit()

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        pagina = client.get('/admin').get_data(as_text=True)
        usuarios = client.get('/api/admin/usuarios').get_json()

    cliente = next(usuario for usuario in usuarios if usuario['email'] == 'whatsapp@leyly.com')
    assert cliente['whatsapp_url'] == 'https://wa.me/5581991189059'
    assert 'id="buscar-usuario"' in pagina
    assert 'filtrarUsuarios(this.value)' in pagina
    assert 'function valorBuscaEmCentavos(termo)' in pagina
    assert 'data-pedido-usuario' in pagina
    assert 'Total do pedido:' in pagina
    assert "carregarPainelUnificado(); adicionarLinhaCor('cad_color_rows');" in pagina
    assert "if (document.hidden) return;" in pagina
    assert "else if (pageId === 'relatorios') {" in pagina
    assert 'carregarMarketingRelatorio();' in pagina
    assert "document.getElementById('kpi-abertos').innerText = countsDashboard.ABERTO;" in pagina
    assert "document.getElementById('kpi-pagamento').innerText = countsDashboard.PAGAMENTO;" in pagina
    assert 'Carrinhos Abertos no Período' in pagina
    assert 'Aguardando Pagamento no Período' in pagina
    assert 'valor total do pedido' in pagina


def test_historico_usuario_inclui_pedidos_de_todos_os_status(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    with app.app_context():
        usuario = Usuario(nome='Cliente Histórico', email='historico@leyly.com', senha='hash')
        db.session.add(usuario)
        db.session.flush()
        db.session.add_all([
            Pedido(usuario_id=usuario.id, status=status, itens=json.dumps([
                {'nome': 'Produto teste', 'cor': 'Azul', 'tamanho': 'M', 'quantidade': 2, 'preco': 200},
                {'nome': 'Produto extra', 'cor': 'Preto', 'tamanho': 'P', 'quantidade': 1, 'preco': 50},
            ]), valor_total=450, frete_estimado=15, frete_tipo='Excursão')
            for status in ('PAGO', 'ABANDONADO', 'CANCELADO', 'PAGAMENTO')
        ])
        db.session.flush()
        produto = Produto(
            nome='Produto recuperável',
            preco=200,
            etiqueta='TESTE',
            imagem_url='img/teste.jpg',
        )
        db.session.add(produto)
        db.session.flush()
        pedido_abandonado = Pedido.query.filter_by(usuario_id=usuario.id, status='ABANDONADO').one()
        pedido_abandonado.itens = '[]'
        pedido_abandonado.valor_total = 0
        db.session.add(EstoqueMovimento(
            produto_id=produto.id,
            pedido_id=pedido_abandonado.id,
            usuario_id=usuario.id,
            cor='Azul',
            tamanho='M',
            quantidade=2,
            tipo='ENTRADA',
            origem='PEDIDO',
            motivo='Atualização de pedido em aberto',
        ))
        produto_id = produto.id
        usuario_id = usuario.id
        db.session.commit()

    with app.test_client() as client:
        sem_login = client.get(f'/api/admin/usuarios/{usuario_id}/pedidos')
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        usuarios = client.get('/api/admin/usuarios').get_json()
        historico = client.get(f'/api/admin/usuarios/{usuario_id}/pedidos')

    usuario_resposta = next(usuario for usuario in usuarios if usuario['id'] == usuario_id)
    pedidos = historico.get_json()
    assert sem_login.status_code == 403
    assert historico.status_code == 200
    assert usuario_resposta['pedidos'] == 1
    assert usuario_resposta['total_pedidos'] == 4
    assert usuario_resposta['valores_pedidos'] == [465, 465, 465]
    assert {pedido['status'] for pedido in pedidos} == {'PAGO', 'ABANDONADO', 'CANCELADO', 'PAGAMENTO'}
    pedidos_com_itens_salvos = [pedido for pedido in pedidos if pedido['status'] != 'ABANDONADO']
    assert all(len(pedido['itens']) == 2 for pedido in pedidos_com_itens_salvos)
    assert all(pedido['itens'][0]['preco_unitario'] == 200 for pedido in pedidos_com_itens_salvos)
    assert all(pedido['subtotal_itens'] == 450 for pedido in pedidos_com_itens_salvos)
    assert all(pedido['frete'] == 15 and pedido['total_pedido'] == 465 for pedido in pedidos_com_itens_salvos)
    pedido_abandonado = next(pedido for pedido in pedidos if pedido['status'] == 'ABANDONADO')
    assert pedido_abandonado['itens_recuperados'] is True
    assert pedido_abandonado['itens'] == [{
        'id': produto_id,
        'nome': 'Produto recuperável',
        'cor': 'Azul',
        'tamanho': 'M',
        'quantidade': 2,
        'preco_unitario': None,
    }]
    assert pedido_abandonado['subtotal_itens'] is None
    assert pedido_abandonado['frete'] is None
    assert pedido_abandonado['total_pedido'] is None


def test_admin_dashboard_ignora_respostas_de_periodos_antigos(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        pagina = client.get('/admin').get_data(as_text=True)

    assert 'const periodoAtual = parametrosPeriodoAdmin();' in pagina
    assert pagina.count('if (requisicaoAtual !== requisicaoPainelUnificado) return;') == 3
    assert 'if (requisicaoAtual !== requisicaoGraficosRelatorios) return;' in pagina


def test_admin_cadastra_usuario_com_privilegios_independentes(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()

    with app.test_client() as client:
        sem_login_admin = client.post('/api/admin/usuarios', json={
            'nome': 'Cliente Privilegiado',
            'whatsapp': '81999990000',
            'pedido_sem_minimo': True,
        })
        assert sem_login_admin.status_code == 403

        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True

        criado = client.post('/api/admin/usuarios', json={
            'nome': '  Cliente   Privilegiado ',
            'whatsapp': '+55 (81) 99999-0000',
            'pedido_sem_minimo': True,
            'especial': False,
        })
        assert criado.status_code == 200
        assert criado.get_json()['sucesso'] is True

        usuario = next(
            item for item in client.get('/api/admin/usuarios').get_json()
            if item['id'] == criado.get_json()['id']
        )
        assert usuario['nome'] == 'Cliente Privilegiado'
        assert usuario['pedido_sem_minimo'] is True
        assert usuario['especial'] is False

        login = client.post('/api/login', json={
            'nome': 'Cliente Privilegiado',
            'whatsapp': '5581999990000',
        })
        assert login.get_json()['sucesso'] is True
        pagina = client.get('/').get_data(as_text=True)
        assert 'SUA CONTA PODE COMPRAR SEM VALOR MÍNIMO.' in pagina
        assert 'id="wholesaleMinimumProgress"' not in pagina

        ativar_pagamento_externo = client.post(
            f"/api/admin/usuarios/{usuario['id']}/especial",
            json={'especial': True},
        )
        assert ativar_pagamento_externo.get_json()['especial'] is True
        desativar_sem_minimo = client.post(
            f"/api/admin/usuarios/{usuario['id']}/pedido-sem-minimo",
            json={'pedido_sem_minimo': False},
        )
        assert desativar_sem_minimo.get_json()['pedido_sem_minimo'] is False

        duplicado = client.post('/api/admin/usuarios', json={
            'nome': 'Outro usuário',
            'whatsapp': '+55 (81) 99999-0000',
        })
        assert duplicado.status_code == 409

    with app.app_context():
        usuario_db = db.session.get(Usuario, criado.get_json()['id'])
        assert usuario_db.pedido_sem_minimo is False
        assert usuario_db.cliente_especial is True


def test_admin_seleciona_categoria_manual_e_mantem_sugestao_pelo_nome(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    with app.app_context():
        produto = Produto(codigo='CAT-01', nome='Vestido teste', preco=100, etiqueta='NOVO', imagem_url='')
        db.session.add(produto)
        db.session.commit()
        produto_id = produto.id

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True

        pagina_admin = client.get('/admin').get_data(as_text=True)
        assert 'id="cad_categoria"' in pagina_admin
        assert 'id="edit_categoria"' in pagina_admin
        assert 'value="conjunto-calca-top-estampado"' in pagina_admin

        produto_inicial = next(item for item in client.get('/api/admin/produtos').get_json() if item['id'] == produto_id)
        assert produto_inicial['categoria'] == 'vestido-fitness'
        assert produto_inicial['categoria_manual'] is False

        edicao = client.post(f'/api/admin/produtos/editar/{produto_id}', data={
            'codigo': 'CAT-01',
            'nome': 'Vestido teste',
            'categoria': 'top',
        })
        assert edicao.get_json()['sucesso'] is True

        produto_atualizado = next(item for item in client.get('/api/admin/produtos').get_json() if item['id'] == produto_id)
        assert produto_atualizado['categoria'] == 'top'
        assert produto_atualizado['categoria_manual'] is True

        pagina_top = client.get('/?categoria=top').get_data(as_text=True)
        pagina_vestido = client.get('/?categoria=vestido-fitness').get_data(as_text=True)
        assert 'Vestido teste' in pagina_top
        assert 'Vestido teste' not in pagina_vestido


def test_inventario_inicial_tem_referencias_unicas_e_total_esperado():
    inventario = ler_inventario()

    assert len(inventario) == 60
    assert sum(item['referencia'] == '459' for item in inventario) == 1
    assert sum(
        quantidade
        for item in inventario
        for cores in item['estoque'].values()
        for quantidade in cores.values()
    ) == 6704


def test_configurar_uploads_migra_arquivos_legados_sem_sobrescrever_disco(tmp_path, monkeypatch):
    diretorio_estatico = tmp_path / 'static' / 'uploads'
    diretorio_persistente = tmp_path / 'disk' / 'uploads'
    links_criados = []
    diretorio_estatico.mkdir(parents=True)
    diretorio_persistente.mkdir(parents=True)
    (diretorio_estatico / 'imagem-antiga.jpg').write_bytes(b'legado')
    (diretorio_persistente / 'imagem-existente.jpg').write_bytes(b'persistente')
    (diretorio_estatico / 'imagem-existente.jpg').write_bytes(b'versao-do-repositorio')
    monkeypatch.setattr(
        'app.os.symlink',
        lambda destino, origem, target_is_directory: links_criados.append((destino, origem)),
    )

    configurar_diretorio_uploads(str(diretorio_estatico), str(diretorio_persistente), migrar_existentes=True)

    assert links_criados == [(str(diretorio_persistente), str(diretorio_estatico))]
    assert not diretorio_estatico.exists()
    assert (diretorio_persistente / 'imagem-antiga.jpg').read_bytes() == b'legado'
    assert (diretorio_persistente / 'imagem-existente.jpg').read_bytes() == b'persistente'


def test_render_exige_disco_persistente_montado_para_uploads(monkeypatch, tmp_path):
    monkeypatch.setattr('app.os.path.ismount', lambda diretorio: False)

    with pytest.raises(RuntimeError, match='disco persistente'):
        validar_disco_persistente_uploads(str(tmp_path / 'uploads'), em_producao=True)


def test_render_aceita_uploads_dentro_do_disco_persistente(monkeypatch, tmp_path):
    mount_path = tmp_path / 'var' / 'data'
    uploads_path = mount_path / 'uploads'
    monkeypatch.setattr('app.os.path.ismount', lambda diretorio: diretorio == str(mount_path))

    validar_disco_persistente_uploads(str(uploads_path), em_producao=True)


def test_upload_banner_grava_imagem_e_variantes_na_pasta_configurada(monkeypatch, tmp_path):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    app.config['TESTING'] = True
    app.config['UPLOAD_FOLDER'] = str(tmp_path / 'uploads')
    conteudo_imagem = BytesIO()
    Image.new('RGB', (1200, 600), 'red').save(conteudo_imagem, format='PNG')
    conteudo_imagem.seek(0)

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['admin_logado'] = True
        client.get('/api/admin/imagens-site')
        resposta = client.post('/api/admin/imagens-site/banner_hero', data={
            'imagem': (conteudo_imagem, 'banner.png', 'image/png'),
        })

    dados = resposta.get_json()
    assert dados['sucesso'] is True
    with app.app_context():
        imagem_site = ImagemSite.query.filter_by(chave='banner_hero').one()
        assert imagem_site.imagem_url == dados['imagem_url']
    caminho_imagem = tmp_path / dados['imagem_url']
    assert caminho_imagem.is_file()
    assert caminho_imagem.suffix == '.webp'
    with Image.open(caminho_imagem) as imagem:
        assert imagem.format == 'WEBP'
        assert imagem.size == (1080, 540)
    assert caminho_imagem.with_name(f'{caminho_imagem.stem}.gallery.webp').is_file()
    assert caminho_imagem.with_name(f'{caminho_imagem.stem}.thumb.webp').is_file()


def test_upload_gif_animado_redimensiona_sem_perder_animacao(monkeypatch, tmp_path):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    app.config['TESTING'] = True
    app.config['UPLOAD_FOLDER'] = str(tmp_path / 'uploads')
    frames = [
        Image.new('RGB', (1200, 60), cor)
        for cor in ('red', 'blue')
    ]
    conteudo_imagem = BytesIO()
    frames[0].save(
        conteudo_imagem,
        format='GIF',
        save_all=True,
        append_images=frames[1:],
        duration=[120, 250],
        loop=1,
    )
    conteudo_imagem.seek(0)

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['admin_logado'] = True
        client.get('/api/admin/imagens-site')
        resposta = client.post('/api/admin/imagens-site/banner_hero', data={
            'imagem': (conteudo_imagem, 'banner.gif', 'image/gif'),
        })

    assert resposta.get_json()['sucesso'] is True
    caminho_imagem = tmp_path / resposta.get_json()['imagem_url']
    with Image.open(caminho_imagem) as imagem:
        assert imagem.size == (1080, 54)
        assert imagem.n_frames == 2
        assert [frame.info['duration'] for frame in ImageSequence.Iterator(imagem)] == [120, 250]


def test_inventario_soma_cores_repetidas_e_preserva_tamanho_especial():
    inventario = {item['referencia']: item for item in ler_inventario()}

    assert inventario['523']['estoque']['M']['Açaí'] == 8
    assert inventario['461']['estoque']['M']['Caramelo'] == 10
    assert inventario['366']['estoque']['GG2']['Branco'] == 19
    assert inventario['382']['estoque']['G']['Terracota'] == 12


def test_ler_inventario_aceita_gg1_e_gg2(monkeypatch, tmp_path):
    arquivo = tmp_path / 'inventario.txt'
    arquivo.write_text(
        'Conj teste Ref 999\n'
        'GG1\n'
        '2 Preto\n'
        'GG2\n'
        '3 Branco\n',
        encoding='utf-8',
    )
    monkeypatch.setattr(importar_estoque, 'INVENTORY_FILE', arquivo)

    inventario = importar_estoque.ler_inventario()

    assert inventario[0]['estoque']['GG1']['Preto'] == 2
    assert inventario[0]['estoque']['GG2']['Branco'] == 3


def test_ler_inventario_aceita_zerou_e_quantidade_em_linha_separada(monkeypatch, tmp_path):
    arquivo = tmp_path / 'inventario.txt'
    arquivo.write_text(
        'Conj teste Ref 999\n'
        'M\n'
        'Zerou\n'
        'G\n'
        '9\n'
        'Azul marinho\n'
        '3\n'
        'Preto\n',
        encoding='utf-8',
    )
    monkeypatch.setattr(importar_estoque, 'INVENTORY_FILE', arquivo)

    inventario = importar_estoque.ler_inventario()

    assert inventario == [{
        'nome': 'Conj teste',
        'referencia': '999',
        'estoque': {'M': OrderedDict(), 'G': {'Azul marinho': 9, 'Preto': 3}},
    }]


def test_ler_inventario_aceita_cabecalhos_e_cores_no_formato_enviado_pelo_usuario(monkeypatch, tmp_path):
    arquivo = tmp_path / 'inventario.txt'
    arquivo.write_text(
        'Top 2 tiras de viés\n'
        'M\n'
        '7 rosé\n'
        '3Azul marinho\n'
        'G\n'
        'Zerou\n'
        'Conj short e top e tiara ref 518\n'
        'M\n'
        '1 caramelo\n'
        'G\n'
        '0\n'
        'Conj short duplo e top Ref ref 410\n'
        'M\n'
        '1 Pink cereja\n'
        '11rosé\n'
        'G\n'
        '2 preto\n'
        '3Azul marinho\n',
        encoding='utf-8',
    )
    monkeypatch.setattr(importar_estoque, 'INVENTORY_FILE', arquivo)

    inventario = importar_estoque.ler_inventario()
    por_ref = {item['referencia']: item for item in inventario}

    assert '518' in por_ref
    assert por_ref['518']['estoque']['M']['Caramelo'] == 1
    assert por_ref['410']['estoque']['M']['Pink cereja'] == 1
    assert por_ref['410']['estoque']['M']['Rosé'] == 11
    assert por_ref['410']['estoque']['G']['Azul marinho'] == 3
    assert por_ref['410']['estoque']['G']['Preto'] == 2


def test_ler_inventario_cria_referencia_sintetica_para_itens_sem_referencia(monkeypatch, tmp_path):
    arquivo = tmp_path / 'inventario.txt'
    arquivo.write_text(
        'Top 2 tiras de viés\n'
        'M\n'
        '7 rosé\n'
        'G\n'
        '3 Azul marinho\n'
        'Conj short e top e tiara ref 518\n'
        'M\n'
        '1 caramelo\n',
        encoding='utf-8',
    )
    monkeypatch.setattr(importar_estoque, 'INVENTORY_FILE', arquivo)

    inventario = importar_estoque.ler_inventario(gerar_referencia_ausente=True)
    assert {item['referencia'] for item in inventario} == {'0', '518'}
    assert inventario[0]['nome'] == 'Top 2 tiras de viés'
    assert inventario[0]['estoque']['M']['Rosé'] == 7
    assert inventario[0]['estoque']['G']['Azul marinho'] == 3


def test_cores_nomeadas_preservam_cor_de_pedidos_legados():
    assert cor_para_hex('Pink Cereja') == '#c51e62'
    assert nome_cor('#1c1c1a') == 'Preto'
    assert chave_cor('#172b4d') == chave_cor('Azul marinho')
    assert nome_cor('#123456') == 'Personalizada (#123456)'
    variante = variantes_com_cor_hex([{'cor': 'Azul marinho', 'tamanhos': []}])[0]
    assert variante['cor'] == 'Azul marinho'
    assert variante['cor_hex'] == '#172b4d'
    assert variante['cor_nome'] == 'Azul marinho'


def test_cria_produto_novo_com_preco_zero_sem_imagem_e_grade_completa():
    inventario = {item['referencia']: item for item in ler_inventario()}
    produto = criar_produto_sem_cadastro(inventario['366'])

    assert produto.codigo == '366'
    assert produto.nome == 'Short duplo plus size'
    assert produto.preco == 0
    assert produto.imagem_url == ''
    assert produto.estoque_gg == 19
    assert {'cor': 'Branco', 'tamanhos': [{'nome': 'GG2', 'estoque': 19, 'preco': 0.0}]} in json.loads(produto.variantes)


def test_edicao_do_preco_base_atualiza_precos_das_variantes(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    app.config['TESTING'] = True
    produto = Produto(
        codigo='PRECO-TESTE',
        nome='Calça Flare',
        preco=0,
        etiqueta='NOVO',
        imagem_url='',
        variantes=json.dumps([{'cor': 'Preto', 'tamanhos': [
            {'nome': 'M', 'estoque': 8, 'preco': 0},
            {'nome': 'G', 'estoque': 4, 'preco': 75},
        ]}]),
    )
    with app.app_context():
        db.session.add(produto)
        db.session.commit()
        produto_id = produto.id
        variantes = json.loads(produto.variantes)

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['admin_logado'] = True
        resposta = client.post(f'/api/admin/produtos/editar/{produto_id}', data={
            'codigo': 'PRECO-TESTE',
            'nome': 'Calça Flare',
            'preco': '59.90',
            'variantes': json.dumps(variantes),
        })

    assert resposta.get_json()['sucesso'] is True
    with app.app_context():
        produto_atualizado = db.session.get(Produto, produto_id)
        precos = {tamanho['nome']: tamanho['preco'] for tamanho in json.loads(produto_atualizado.variantes)[0]['tamanhos']}
        assert precos == {'M': 59.9, 'G': 75}


def test_sync_carrinho_salva_compra_abaixo_do_minimo_e_checkout_bloqueia(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    app.config['TESTING'] = True
    with app.app_context():
        usuario = Usuario(nome='Cliente', email='cliente-minimo@leyly.com', senha='hash', whatsapp='5581999999999', cliente_especial=True)
        produto = Produto(
            codigo='CARRINHO-MINIMO',
            nome='Blusa Teste',
            preco=150,
            etiqueta='NOVO',
            imagem_url='',
            variantes=json.dumps([{'cor': 'Preto', 'tamanhos': [{'nome': 'P', 'estoque': 5, 'preco': 150}]}]),
        )
        db.session.add_all([usuario, produto])
        db.session.commit()
        usuario_id = usuario.id
        produto_id = produto.id

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['_user_id'] = str(usuario_id)
            sess['_fresh'] = True

        resposta = client.post('/api/carrinho/sync', json={'frete_tipo': 'Correios', 'carrinho': [{
            'id': produto_id,
            'nome': 'Blusa Teste',
            'cor': 'Preto',
            'tamanho': 'P',
            'quantidade': 1,
            'preco': 0,
        }]})
        assert resposta.status_code == 200
        assert resposta.get_json()['sucesso'] is True

        checkout = client.post('/checkout-infinitepay', json={'frete': 0})
        assert checkout.get_json()['sucesso'] is False
        assert '330' in checkout.get_json()['mensagem']

    with app.app_context():
        pedido = Pedido.query.one()
        assert pedido.status == 'ABERTO'
        assert json.loads(pedido.itens)[0]['quantidade'] == 1


def test_produto_pode_ser_ativado_e_inativado_no_estoque(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    app.config['TESTING'] = True
    with app.app_context():
        usuario = Usuario(nome='Cliente', email='cliente-ativo@leyly.com', senha='hash', cliente_especial=True)
        produto = Produto(
            codigo='STATUS-01',
            nome='Calça Ativa',
            preco=500,
            etiqueta='NOVO',
            imagem_url='',
            variantes=json.dumps([{'cor': 'Preto', 'tamanhos': [{'nome': 'M', 'estoque': 5, 'preco': 500}]}]),
        )
        db.session.add_all([usuario, produto])
        db.session.commit()
        usuario_id = usuario.id
        produto_id = produto.id

    admin_client = app.test_client()
    with admin_client.session_transaction() as sess:
        sess['admin_logado'] = True
    pagina_admin = admin_client.get('/admin').get_data(as_text=True)
    assert 'alternarAtivoProduto' in pagina_admin
    assert admin_client.get('/api/admin/produtos').get_json()[0]['ativo'] is True

    desativar = admin_client.post(f'/api/admin/produtos/{produto_id}/ativo', json={'ativo': False})
    assert desativar.get_json() == {'sucesso': True, 'ativo': False}
    assert admin_client.get('/api/produtos/buscar?q=Calça').get_json() == []

    cliente = app.test_client()
    with cliente.session_transaction() as sess:
        sess['_user_id'] = str(usuario_id)
        sess['_fresh'] = True
    reserva_inativa = cliente.post('/api/carrinho/sync', json={'carrinho': [{
        'id': produto_id, 'nome': 'Calça Ativa', 'cor': 'Preto', 'tamanho': 'M', 'quantidade': 1,
    }]})
    assert reserva_inativa.status_code == 409
    assert 'inativo' in reserva_inativa.get_json()['mensagem']

    ativar = admin_client.post(f'/api/admin/produtos/{produto_id}/ativo', json={'ativo': True})
    assert ativar.get_json() == {'sucesso': True, 'ativo': True}
    assert len(admin_client.get('/api/produtos/buscar?q=Calça').get_json()) == 1

    reserva_ativa = cliente.post('/api/carrinho/sync', json={'carrinho': [{
        'id': produto_id, 'nome': 'Calça Ativa', 'cor': 'Preto', 'tamanho': 'M', 'quantidade': 1,
    }]})
    assert reserva_ativa.get_json()['sucesso'] is True

    admin_client.post(f'/api/admin/produtos/{produto_id}/ativo', json={'ativo': False})
    checkout_inativo = cliente.post('/checkout-infinitepay', json={'frete_tipo': 'Excursão'})
    assert checkout_inativo.status_code == 409
    assert 'inativo' in checkout_inativo.get_json()['mensagem']


def test_sync_carrinho_usa_preco_do_catalogo_e_ignora_frete_correios(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    monkeypatch.delenv('WHATSAPP_LOJA', raising=False)
    app = create_app()
    app.config['TESTING'] = True
    with app.app_context():
        usuario = Usuario(nome='Cliente', email='cliente-preco@leyly.com', senha='hash', whatsapp='5581999999999', cliente_especial=True)
        produto = Produto(
            codigo='CARRINHO-PRECO',
            nome='Calça Flare',
            preco=200,
            etiqueta='NOVO',
            imagem_url='',
            variantes=json.dumps([{'cor': 'Preto', 'tamanhos': [{'nome': 'M', 'estoque': 5, 'preco': 200}]}]),
        )
        db.session.add_all([usuario, produto])
        db.session.commit()
        usuario_id = usuario.id
        produto_id = produto.id

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['_user_id'] = str(usuario_id)
            sess['_fresh'] = True
        resposta = client.post('/api/carrinho/sync', json={'frete': 15, 'frete_tipo': 'Correios', 'carrinho': [{
            'id': produto_id,
            'nome': 'Calça Flare',
            'cor': 'Preto',
            'tamanho': 'M',
            'quantidade': 2,
            'preco': 0,
        }]})
        carrinho_salvo = client.get('/api/carrinho').get_json()
        checkout = client.post('/checkout-infinitepay', json={'frete': 15, 'frete_tipo': 'Correios'})

    assert resposta.get_json()['sucesso'] is True
    dados_checkout = checkout.get_json()
    assert dados_checkout['sucesso'] is True
    assert 'wa.me/5581999475717' in dados_checkout['url_whatsapp']
    with app.app_context():
        pedido = Pedido.query.one()
        assert json.loads(pedido.itens)[0]['preco'] == 202
        assert pedido.valor_total == 404
        assert pedido.frete_estimado == 0
    assert carrinho_salvo['carrinho'][0]['preco'] == 202
    assert carrinho_salvo['frete'] == 0


def test_admin_destaca_promocao_e_produto_aparece_antes_na_vitrine(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    app.config['TESTING'] = True
    with app.app_context():
        promocao = Produto(codigo='PROMO', nome='Z Produto em oferta', preco=50, etiqueta='NOVO', imagem_url='img/logo.png', promocao=True)
        promocao_2 = Produto(codigo='PROMO-2', nome='Y Outra oferta', preco=55, etiqueta='NOVO', imagem_url='', promocao=True)
        comum = Produto(codigo='COMUM', nome='A Produto comum', preco=60, etiqueta='NOVO', imagem_url='')
        db.session.add_all([promocao, promocao_2, comum])
        db.session.commit()
        promocao_id = promocao.id

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['admin_logado'] = True
        resposta = client.post(f'/api/admin/produtos/{promocao_id}/promocao', json={'promocao': True})
        assert resposta.status_code == 200
        assert resposta.get_json()['promocao'] is True
        assert next(item for item in client.get('/api/admin/produtos').get_json() if item['id'] == promocao_id)['promocao'] is True
        html = client.get('/').get_data(as_text=True)

    inicio_faixa = html.index('id="promotion-carousel-track"')
    inicio_grade_comum = html.index('class="products-grid"')
    assert inicio_faixa < inicio_grade_comum
    assert html.count('class="promotion-carousel-slide"') == 2
    assert 'id="promotion-carousel-next"' in html
    assert html.index('Z Produto em oferta') < html.index('A Produto comum')
    assert 'src="/static/img/logo.png"' in html
    assert 'class="floating-whatsapp" href="https://wa.me/5581999475717"' in html
    assert 'Y Outra oferta' not in html[inicio_grade_comum:]
    assert 'PROMOÇÃO' in html


def test_cotacao_automatica_dos_correios_esta_desativada(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    monkeypatch.setenv('CEP_ORIGEM', '55750-000')
    app = create_app()
    app.config['TESTING'] = True
    with app.app_context():
        usuario = Usuario(nome='Cliente', email='cliente-frete@leyly.com', senha='hash', whatsapp='5581999999999')
        db.session.add(usuario)
        db.session.commit()
        usuario_id = usuario.id

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['_user_id'] = str(usuario_id)
            sess['_fresh'] = True
        resposta = client.post('/calcular-frete', json={
            'cep': '01001-000',
            'carrinho': [{'quantidade': 3}],
        })

    dados = resposta.get_json()
    assert resposta.status_code == 410
    assert dados['sucesso'] is False
    assert 'desativada' in dados['mensagem']


def test_medidas_do_produto_sao_salvas_aplicadas_a_todos_e_usadas_no_peso(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    app.config['TESTING'] = True
    with app.app_context():
        primeiro = Produto(codigo='MED-01', nome='Peça 1', preco=100, etiqueta='NOVO', imagem_url='')
        segundo = Produto(codigo='MED-02', nome='Peça 2', preco=100, etiqueta='NOVO', imagem_url='')
        db.session.add_all([primeiro, segundo])
        db.session.commit()
        ids = [primeiro.id, segundo.id]

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        dimensoes_incompletas = client.post(f'/api/admin/produtos/editar/{ids[0]}', data={
            'comprimento_cm': '32.5',
        })
        assert dimensoes_incompletas.status_code == 400
        resposta = client.post(f'/api/admin/produtos/editar/{ids[0]}', data={
            'comprimento_cm': '32.5',
            'largura_cm': '21',
            'altura_cm': '4.5',
            'peso_gramas': '750',
            'aplicar_medidas_a_todos': 'true',
        })
        assert resposta.get_json()['sucesso'] is True
        produtos_admin = client.get('/api/admin/produtos').get_json()

    with app.app_context():
        assert all(produto['comprimento_cm'] == 32.5 for produto in produtos_admin)
        assert all(produto['largura_cm'] == 21 for produto in produtos_admin)
        assert all(produto['altura_cm'] == 4.5 for produto in produtos_admin)
        assert all(produto['peso_gramas'] == 750 for produto in produtos_admin)
        assert peso_total_carrinho([
            {'id': ids[0], 'quantidade': 2},
            {'id': ids[1], 'quantidade': 1},
        ], 400) == 2250


def test_whatsapp_da_loja_usa_o_numero_informado(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    monkeypatch.delenv('WHATSAPP_LOJA', raising=False)
    app = create_app()

    assert app.config['WHATSAPP_LOJA'] == '5581999475717'


def test_login_google_cria_conta_com_email_verificado(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    app.config['TESTING'] = True

    class ClienteGoogleFalso:
        def authorize_access_token(self):
            return {'userinfo': {
                'sub': 'google-sub-123',
                'email': 'Cliente@Gmail.com',
                'email_verified': True,
                'name': 'Cliente Gmail',
            }}

    app.extensions['google_oauth'] = ClienteGoogleFalso()
    with app.test_client() as client:
        resposta = client.get('/login/google/callback')
        assert resposta.status_code == 302
        pagina = client.get('/').get_data(as_text=True)

    assert 'OLÁ, CLIENTE (SAIR)' in pagina
    with app.app_context():
        usuario = Usuario.query.filter_by(email='cliente@gmail.com').one()
        assert usuario.google_sub == 'google-sub-123'
        assert usuario.whatsapp is None


def test_login_google_vincula_conta_existente_pelo_email_verificado(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    with app.app_context():
        usuario = Usuario(nome='Cliente Existente', email='cliente@gmail.com', senha='hash')
        db.session.add(usuario)
        db.session.commit()
        usuario_id = usuario.id

    class ClienteGoogleFalso:
        def authorize_access_token(self):
            return {'userinfo': {
                'sub': 'google-sub-existente',
                'email': 'CLIENTE@gmail.com',
                'email_verified': True,
                'name': 'Cliente Existente',
            }}

    app.extensions['google_oauth'] = ClienteGoogleFalso()
    with app.test_client() as client:
        resposta = client.get('/login/google/callback')
        assert resposta.status_code == 302
        pagina = client.get('/').get_data(as_text=True)

    assert 'OLÁ, CLIENTE (SAIR)' in pagina
    with app.app_context():
        assert Usuario.query.count() == 1
        usuario = db.session.get(Usuario, usuario_id)
        assert usuario.google_sub == 'google-sub-existente'
        assert usuario.senha == 'hash'


def test_login_google_nao_cria_conta_com_email_nao_verificado(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()

    class ClienteGoogleFalso:
        def authorize_access_token(self):
            return {'userinfo': {
                'sub': 'google-sub-nao-verificado',
                'email': 'nao-verificado@gmail.com',
                'email_verified': False,
                'name': 'Conta Inválida',
            }}

    app.extensions['google_oauth'] = ClienteGoogleFalso()
    with app.test_client() as client:
        resposta = client.get('/login/google/callback')
        assert resposta.status_code == 302
        pagina = client.get('/').get_data(as_text=True)

    assert 'não confirmou um e-mail válido' in pagina
    with app.app_context():
        assert Usuario.query.count() == 0


def test_login_de_cliente_nao_exibe_opcoes_alem_de_nome_e_whatsapp(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    monkeypatch.setenv('GOOGLE_CLIENT_ID', 'cliente-oauth-teste')
    monkeypatch.setenv('GOOGLE_CLIENT_SECRET', 'segredo-oauth-teste')
    app = create_app()

    with app.test_client() as client:
        html = client.get('/').get_data(as_text=True)

    assert 'Continuar com Google' not in html
    assert 'id="loginNome"' in html
    assert 'id="loginWhatsapp"' in html
    assert 'id="loginEmail"' not in html


def test_login_google_usa_callback_https_no_render(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    app.config['IS_RENDER'] = True

    class ClienteGoogleFalso:
        def authorize_redirect(self, redirect_uri):
            from flask import redirect
            return redirect(redirect_uri)

    app.extensions['google_oauth'] = ClienteGoogleFalso()
    with app.test_client() as client:
        resposta = client.get('/login/google')

    assert resposta.status_code == 302
    assert resposta.location == 'https://localhost/login/google/callback'


def test_catalogo_vazio_planeja_criacao_das_60_referencias():
    correspondencias, problemas = planejar_importacao([], ler_inventario())

    assert len(correspondencias) == 60
    assert not problemas
    assert all(produto is None and metodo == 'novo produto' for _, produto, metodo in correspondencias)


def test_vitrine_omite_imagens_antigas_ausentes_e_serve_banners(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    with app.app_context():
        db.session.add(Produto(
            codigo='473',
            nome='Conj short saia e top',
            preco=0,
            etiqueta='NOVO',
            imagem_url='uploads/arquivo-que-nao-existe.pdf',
            cores=json.dumps(['Azul marinho']),
            variantes=json.dumps([{'cor': 'Azul marinho', 'tamanhos': [{'nome': 'M', 'estoque': 7, 'preco': 0}]}]),
        ))
        produto = Produto.query.filter_by(codigo='473').one()
        db.session.add(ProdutoImagem(produto=produto, imagem_url='uploads/arquivo-que-nao-existe.pdf', ordem=0))
        db.session.commit()

    client = app.test_client()
    resposta = client.get('/')
    html = resposta.get_data(as_text=True)
    assert resposta.status_code == 200
    assert 'class="hero-section"' in html
    assert 'VER CATÁLOGO DE ATACADO' not in html
    assert 'ABASTEÇA.' not in html
    assert 'Foto não cadastrada' in html
    assert 'Preço pendente no estoque' in html
    assert 'src="/static/"' not in html
    assert 'arquivo-que-nao-existe.pdf' not in html
    assets = (
        'banner_hero1.jpeg', 'banner_macaquinho.jpeg', 'banner_lounge.jpeg',
        'cat_conjuntos.jpeg', 'cat_leggings.jpeg', 'cat_casacos.jpeg', 'cat_tops.jpeg',
    )
    assert all(client.get(f'/static/img/{asset}').status_code == 200 for asset in assets)


def test_vitrine_filtra_por_categoria_e_mantem_referencias_distintas(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()

    with app.app_context():
        db.session.add_all([
            Produto(codigo='001', nome='Vestido esportivo', preco=99.9, etiqueta='NOVO', imagem_url='', promocao=True),
            Produto(codigo='002', nome='Vestido esportivo', preco=109.9, etiqueta='NOVO', imagem_url='', promocao=True),
            Produto(codigo='003', nome='Top 2 tiras de viés', preco=69.9, etiqueta='NOVO', imagem_url=''),
            Produto(codigo='004', nome='Legging com bolso', preco=89.9, etiqueta='NOVO', imagem_url=''),
        ])
        db.session.commit()

    with app.test_client() as client:
        resposta = client.get('/?categoria=vestido-fitness')
        assert resposta.status_code == 200
        html = resposta.get_data(as_text=True)
        assert 'Vestido esportivo' in html
        assert 'REF 001' in html
        assert 'REF 002' in html
        assert 'Top 2 tiras de viés' not in html
        assert 'Legging com bolso' not in html
        assert html.count('class="promotion-carousel-slide"') == 2
        assert html.count('class="product-card"') == 2


def test_paginacao_preserva_categoria_selecionada(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    with app.app_context():
        db.session.add_all([
            Produto(codigo=f'VEST-{indice:02}', nome=f'Vestido fitness {indice:02}', preco=100, etiqueta='NOVO', imagem_url='')
            for indice in range(17)
        ])
        db.session.commit()

    with app.test_client() as client:
        resposta = client.get('/?categoria=vestido-fitness&page=2')

    html = resposta.get_data(as_text=True)
    assert resposta.status_code == 200
    assert 'Vestido fitness 16' in html
    assert 'Vestido fitness 00</h3>' not in html
    assert 'href="/?page=1&amp;categoria=vestido-fitness#loja"' in html
    assert 'COMPRE POR CATEGORIA' not in html


def test_api_cadastro_rejeita_pdf_sem_criar_produto(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    app.config['TESTING'] = True

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['admin_logado'] = True
        resposta = client.post('/api/admin/produtos/cadastrar', data={
            'codigo': 'PDF-404',
            'nome': 'Arquivo inválido',
            'preco': '10',
            'grade': json.dumps([{'nome': 'M', 'estoque': 1, 'preco': 10}]),
            'cores': json.dumps(['Preto']),
            'variantes': json.dumps([{'cor': 'Preto', 'tamanhos': [{'nome': 'M', 'estoque': 1, 'preco': 10}]}]),
            'imagens': (BytesIO(b'%PDF-1.7 arquivo'), 'catalogo.pdf', 'application/pdf'),
        })

    assert resposta.status_code == 400
    assert 'somente imagens' in resposta.get_json()['mensagem']
    with app.app_context():
        assert Produto.query.filter_by(codigo='PDF-404').count() == 0


def test_api_cadastro_aceita_preco_por_tamanho_em_multiplas_cores(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    app.config['TESTING'] = True
    conteudo_imagem = BytesIO()
    Image.new('RGB', (12, 12), 'red').save(conteudo_imagem, format='PNG')
    conteudo_imagem.seek(0)
    variantes = [
        {'cor': 'Preto', 'tamanhos': [
            {'nome': 'M', 'estoque': 3, 'preco': 90},
            {'nome': 'G', 'estoque': 2, 'preco': 95},
        ]},
        {'cor': 'Azul', 'tamanhos': [
            {'nome': 'P', 'estoque': 1, 'preco': 92},
        ]},
    ]

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['admin_logado'] = True
        resposta = client.post('/api/admin/produtos/cadastrar', data={
            'codigo': 'MULTI-COR',
            'nome': 'Produto com preço por tamanho',
            'categoria': 'short-top',
            'preco': '',
            'grade': json.dumps(variantes[0]['tamanhos']),
            'cores': json.dumps(['Preto', 'Azul']),
            'variantes': json.dumps(variantes),
            'imagens': (conteudo_imagem, 'produto.png', 'image/png'),
        })

    assert resposta.status_code == 200, resposta.get_json()
    assert resposta.get_json()['sucesso'] is True
    with app.app_context():
        produto = Produto.query.filter_by(codigo='MULTI-COR').one()
        assert produto.categoria == 'short-top'
        variantes_salvas = json.loads(produto.variantes)
        assert [tamanho['preco'] for tamanho in variantes_salvas[0]['tamanhos']] == [90, 95]
        assert variantes_salvas[1]['tamanhos'][0]['preco'] == 92


def test_apply_cria_60_produtos_e_nao_duplica_na_reexecucao(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    app.config['TESTING'] = True
    monkeypatch.setattr(importar_estoque, 'create_app', lambda: app)
    monkeypatch.setattr(sys, 'argv', ['scripts.importar_estoque', '--apply'])

    assert importar_estoque.main() == 0
    with app.app_context():
        assert Produto.query.count() == 60
        produto = Produto.query.filter_by(codigo='056').one()
        assert produto.preco == 0
        assert produto.imagem_url == ''
        assert ImportacaoEstoque.query.count() == 1

    assert importar_estoque.main() == 0
    with app.app_context():
        assert Produto.query.count() == 60


def test_importacao_por_arquivo_texto_adiciona_itens_novos(monkeypatch, tmp_path):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    app.config['TESTING'] = True
    monkeypatch.setattr(importar_estoque, 'create_app', lambda: app)

    arquivo = tmp_path / 'lote-novo.txt'
    arquivo.write_text(
        'Conj teste lote novo Ref 999\n'
        'M\n'
        '2 Azul marinho\n'
        '1 Preto\n'
        'G\n'
        '3 Verde militar\n'
        '1 Rosé\n',
        encoding='utf-8',
    )

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['admin_logado'] = True
        resposta = client.post('/api/admin/importar-estoque', data={
            'arquivo': (arquivo.open('rb'), 'lote-novo.txt'),
        })

    assert resposta.status_code == 200
    dados = resposta.get_json()
    assert dados['sucesso'] is True
    assert dados['importada'] is True
    with app.app_context():
        produto = Produto.query.filter_by(codigo='999').first()
        assert produto is not None
        assert produto.estoque_m == 3
        assert produto.estoque_g == 4


def test_importacao_por_arquivo_texto_aceita_campo_arquivo_alternativo(monkeypatch, tmp_path):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    app.config['TESTING'] = True
    monkeypatch.setattr(importar_estoque, 'create_app', lambda: app)

    arquivo = tmp_path / 'lote-alternativo.txt'
    arquivo.write_text(
        'Conj lote alternativo Ref 998\n'
        'M\n'
        '2 Azul marinho\n'
        '1 Preto\n',
        encoding='utf-8',
    )

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['admin_logado'] = True
        resposta = client.post('/api/admin/importar-estoque', data={
            'file': (arquivo.open('rb'), 'lote-alternativo.txt'),
        })

    assert resposta.status_code == 200
    dados = resposta.get_json()
    assert dados['sucesso'] is True
    assert dados['importada'] is True
    with app.app_context():
        produto = Produto.query.filter_by(codigo='998').first()
        assert produto is not None
        assert produto.estoque_m == 3


def test_importacao_por_arquivo_texto_pode_adicionar_referencia_nova_apos_importacao_inicial(monkeypatch, tmp_path):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    app.config['TESTING'] = True
    monkeypatch.setattr(importar_estoque, 'create_app', lambda: app)

    with app.app_context():
        db.session.add(ImportacaoEstoque(chave=importar_estoque.IMPORT_KEY))
        db.session.commit()

    arquivo = tmp_path / 'lote-novo-ref-456.txt'
    arquivo.write_text(
        'Conj short saia e top e tiara ref 456\n'
        'M\n'
        '7 rosé\n'
        '3 Azul neblina\n'
        '1 verde militar\n'
        '2 grafite\n'
        'G\n'
        '9 Azul marinho\n',
        encoding='utf-8',
    )

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['admin_logado'] = True
        resposta = client.post('/api/admin/importar-estoque', data={
            'arquivo': (arquivo.open('rb'), 'lote-novo-ref-456.txt'),
        })

    assert resposta.status_code == 200
    dados = resposta.get_json()
    assert dados['sucesso'] is True
    assert dados['importada'] is True
    with app.app_context():
        produto = Produto.query.filter_by(codigo='456').first()
        assert produto is not None
        assert produto.nome == 'Conj short saia e top e tiara'
        assert produto.estoque_m == 13
        assert produto.estoque_g == 9


def test_api_importacao_em_lote_reutiliza_logica_de_estoque(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    app.config['TESTING'] = True
    monkeypatch.setattr(importar_estoque, 'create_app', lambda: app)

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['admin_logado'] = True
        resposta = client.post('/api/admin/importar-estoque')

    assert resposta.status_code in (200, 400)
    dados = resposta.get_json()
    assert 'sucesso' in dados
    assert 'mensagem' in dados


def test_api_impede_referencia_duplicada_no_cadastro_e_na_edicao(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    app.config['TESTING'] = True
    with app.app_context():
        db.session.add_all([
            Produto(codigo='REF-10', nome='Produto 10', preco=10, etiqueta='TESTE', imagem_url=''),
            Produto(codigo='REF-20', nome='Produto 20', preco=10, etiqueta='TESTE', imagem_url=''),
        ])
        db.session.commit()

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['admin_logado'] = True
        cadastro = client.post('/api/admin/produtos/cadastrar', data={'codigo': ' ref-10 ', 'nome': 'Cópia'})
        edicao = client.post('/api/admin/produtos/editar/2', data={'codigo': 'REF-10', 'nome': 'Produto 20'})

    assert cadastro.status_code == 409
    assert cadastro.get_json()['sucesso'] is False
    assert edicao.status_code == 409
    assert edicao.get_json()['sucesso'] is False


def test_indice_unico_do_banco_bloqueia_referencia_com_caixa_diferente(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    with app.app_context():
        db.session.add(Produto(codigo='REF-30', nome='Produto 30', preco=10, etiqueta='TESTE', imagem_url=''))
        db.session.commit()
        db.session.add(Produto(codigo='ref-30', nome='Duplicado', preco=10, etiqueta='TESTE', imagem_url=''))
        with pytest.raises(IntegrityError):
            db.session.commit()
        db.session.rollback()
        assert Produto.query.count() == 1


def test_uploads_rejeitam_pdf_e_arquivo_disfarçado_de_imagem():
    pdf = FileStorage(stream=BytesIO(b'%PDF-1.7 arquivo'), filename='catalogo.pdf', content_type='application/pdf')
    pdf_disfarçado = FileStorage(stream=BytesIO(b'%PDF-1.7 arquivo'), filename='catalogo.jpg', content_type='image/jpeg')

    with pytest.raises(ValueError, match='somente imagens'):
        validar_arquivos_imagem([pdf])
    with pytest.raises(ValueError, match='imagem válida'):
        validar_arquivos_imagem([pdf_disfarçado])


def test_upload_jpeg_valido_e_aceito_com_stream_rebobinado():
    conteudo = BytesIO()
    Image.new('RGB', (1, 1), color='red').save(conteudo, format='JPEG')
    conteudo.seek(0)
    upload = FileStorage(stream=conteudo, filename='produto.jpg', content_type='image/jpeg')

    assert validar_arquivos_imagem([upload]) == [upload]
    assert upload.stream.tell() == 0


def test_api_exclui_imagem_ativa_e_mantem_outra_imagem(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    app.config['TESTING'] = True

    with app.app_context():
        produto = Produto(
            codigo='IMG-77', nome='Produto com fotos', preco=99, etiqueta='TESTE', imagem_url='uploads/primeira.jpg'
        )
        db.session.add(produto)
        db.session.commit()
        img1 = ProdutoImagem(produto=produto, imagem_url='uploads/primeira.jpg', ordem=0)
        img2 = ProdutoImagem(produto=produto, imagem_url='uploads/segunda.jpg', ordem=1)
        db.session.add_all([img1, img2])
        db.session.commit()
        produto_id = produto.id
        imagem_id = img1.id

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['admin_logado'] = True
        resposta = client.post(f'/api/admin/produtos/{produto_id}/imagens/{imagem_id}/excluir')

    assert resposta.status_code == 200
    resposta_json = resposta.get_json()
    assert resposta_json['sucesso'] is True

    with app.app_context():
        produto_atualizado = Produto.query.get(produto_id)
        assert produto_atualizado.imagem_url == 'uploads/segunda.jpg'
        assert ProdutoImagem.query.filter_by(produto_id=produto_id).count() == 1


def test_imagem_disponivel_detecta_assets_e_ignora_caminhos_ausentes(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    with app.app_context():
        assert imagem_disponivel('img/banner_hero1.jpeg')
        assert not imagem_disponivel('uploads/arquivo-que-nao-existe.pdf.gallery.webp')
        assert not imagem_disponivel('../instance/image-originals/banner_hero1.jpg')
