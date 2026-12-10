import gzip
import json
import logging

from flask import jsonify
from werkzeug.security import generate_password_hash
from sqlalchemy import event, inspect
from sqlalchemy.dialects import postgresql

from app import create_app, db
from app.models import Admin, EstoqueMovimento, Pedido, Produto, Usuario
from app.routes import (
    ADMIN_PANEL_CACHE_TTL_SECONDS,
    _consulta_clientes_dashboard,
    _consulta_fretes_dashboard,
    _get_admin_panel_cache,
    _set_admin_panel_cache,
)


def _criar_app_admin(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    app.config['TESTING'] = True
    with app.app_context():
        db.drop_all()
        db.create_all()
        admin = Admin(
            email='painel-admin@leyly.com',
            senha=generate_password_hash('senha-painel-admin'),
            tipo_acesso='admin',
        )
        cliente = Usuario(
            nome='Cliente Painel',
            email='cliente-painel@leyly.com',
            senha='hash',
        )
        produto = Produto(
            codigo='PAINEL-01',
            nome='Produto Painel',
            preco=25,
            etiqueta='TESTE',
            imagem_url='img/produto.jpg',
            variantes=json.dumps([{
                'cor': 'Verde',
                'tamanhos': [{'nome': 'M', 'estoque': 3, 'preco': 25}],
            }]),
        )
        db.session.add_all([admin, cliente, produto])
        db.session.flush()
        pedido_pago = Pedido(
            usuario_id=cliente.id,
            nome_cliente=cliente.nome,
            status='PAGO',
            forma_pagamento='MERCADO_PAGO',
            frete_tipo='Correios',
            itens=json.dumps([{
                'id': produto.id,
                'nome': 'Produto Painel',
                'tamanho': 'M',
                'quantidade': 2,
                'preco': 101,
            }]),
            valor_total=202,
        )
        pedido_aberto = Pedido(
            usuario_id=cliente.id,
            nome_cliente=cliente.nome,
            status='ABERTO',
            itens=json.dumps([{
                'id': produto.id,
                'nome': 'Produto Painel',
                'tamanho': 'M',
                'quantidade': 1,
                'preco': 25,
            }]),
            valor_total=25,
        )
        pedido_abandonado = Pedido(
            usuario_id=cliente.id,
            nome_cliente=cliente.nome,
            status='ABANDONADO',
            itens='[]',
            valor_total=50,
        )
        db.session.add_all([pedido_pago, pedido_aberto, pedido_abandonado])
        db.session.commit()
        ids = {
            'produto': produto.id,
            'pedido_pago': pedido_pago.id,
            'pedido_aberto': pedido_aberto.id,
        }
    return app, ids


def _login(client):
    resposta = client.post(
        '/admin/login',
        data={'email': 'painel-admin@leyly.com', 'senha': 'senha-painel-admin'},
    )
    assert resposta.status_code == 302


def test_dashboard_agrega_metricas_sem_alterar_os_totais_existentes(monkeypatch):
    app, _ = _criar_app_admin(monkeypatch)
    with app.test_client() as client:
        _login(client)
        resposta = client.get('/api/admin/dashboard')

    assert resposta.status_code == 200
    dados = resposta.get_json()
    assert dados['kpis']['faturamento'] == 202
    assert dados['kpis']['pecas_vendidas'] == 2
    assert dados['kpis']['valor_perdido'] == 50
    assert dados['kpis']['total_financeiro_estoque'] == 75
    assert dados['atuais']['pedidos_abertos'] == 1
    assert dados['graficos']['produtos_data'] == [2]
    assert dados['graficos']['fretes_labels'] == ['Correios']


def test_dashboard_prioriza_nome_salvo_no_pedido_ao_agrupar_clientes(monkeypatch):
    app, ids = _criar_app_admin(monkeypatch)
    with app.app_context():
        pedido = db.session.get(Pedido, ids['pedido_pago'])
        pedido.nome_cliente = 'Nome no pedido'
        db.session.commit()

    with app.test_client() as client:
        _login(client)
        dados = client.get('/api/admin/dashboard').get_json()

    assert dados['graficos']['clientes_labels'] == ['Nome no pedido...']
    assert dados['graficos']['clientes_data'] == [1]


def test_agrupamento_de_clientes_usa_a_mesma_expressao_no_postgresql(monkeypatch):
    app, _ = _criar_app_admin(monkeypatch)
    with app.app_context():
        compilada = _consulta_clientes_dashboard(True).statement.compile(
            dialect=postgresql.dialect(),
        )
        fretes_compilada = str(
            _consulta_fretes_dashboard(True).statement.compile(
                dialect=postgresql.dialect(),
            )
        )

    trecho_select, trecho_group_by = str(compilada).split(' GROUP BY ', 1)
    expressao_select = trecho_select[len('SELECT '):].split(' AS cliente_nome', 1)[0]
    assert expressao_select == trecho_group_by
    assert 'GROUP BY pedido.frete_tipo' in fretes_compilada
    assert 'GROUP BY coalesce' not in fretes_compilada


def test_fretes_nulos_e_vazios_sao_combinados_em_nao_selecionado(monkeypatch):
    app, ids = _criar_app_admin(monkeypatch)
    with app.app_context():
        pedido_pago = db.session.get(Pedido, ids['pedido_pago'])
        pedido_pago.frete_tipo = None
        pedido_vazio = Pedido(
            usuario_id=pedido_pago.usuario_id,
            nome_cliente='Cliente Painel',
            status='PAGO',
            frete_tipo='',
            itens='[]',
            valor_total=0,
        )
        db.session.add(pedido_vazio)
        db.session.commit()

    with app.test_client() as client:
        _login(client)
        dados = client.get('/api/admin/dashboard').get_json()

    assert dados['graficos']['fretes_labels'] == ['Não Selecionado']
    assert dados['graficos']['fretes_data'] == [2]


def test_falha_do_dashboard_e_logada_e_retorna_erro_controlado(monkeypatch, caplog):
    app, _ = _criar_app_admin(monkeypatch)

    def falhar_dashboard():
        raise RuntimeError('falha interna de teste')

    monkeypatch.setattr('app.routes._carregar_dados_dashboard_admin', falhar_dashboard)
    caplog.set_level(logging.ERROR)
    with app.test_client() as client:
        _login(client)
        resposta = client.get('/api/admin/dashboard')

    assert resposta.status_code == 500
    assert resposta.get_json()['sucesso'] is False
    assert 'falha interna de teste' not in resposta.get_data(as_text=True)
    assert 'Falha ao carregar o dashboard administrativo' in caplog.text


def test_listagem_de_pedidos_descarta_campos_pesados_dos_itens(monkeypatch):
    app, ids = _criar_app_admin(monkeypatch)
    with app.app_context():
        pedido = db.session.get(Pedido, ids['pedido_aberto'])
        itens = json.loads(pedido.itens)
        itens[0]['imagem_base64'] = 'data:image/webp;base64,' + ('A' * 100_000)
        itens[0]['snapshot_produto'] = {'dados_legados': 'B' * 100_000}
        pedido.itens = json.dumps(itens)
        db.session.commit()

    with app.test_client() as client:
        _login(client)
        resposta = client.get('/api/admin/pedidos')

    assert resposta.status_code == 200
    pedido = next(item for item in resposta.get_json() if item['id'] == ids['pedido_aberto'])
    item = pedido['itens'][0]
    assert item['nome'] == 'Produto Painel'
    assert item['quantidade'] == 1
    assert item['codigo'] == 'PAINEL-01'
    assert 'imagem_url' in item
    assert 'imagem_base64' not in item
    assert 'snapshot_produto' not in item
    assert item['subtotal'] == 25
    assert len(resposta.data) < 150_000

    with app.test_client() as client:
        _login(client)
        detalhes = client.get(f"/api/admin/pedidos/{ids['pedido_aberto']}")

    assert detalhes.status_code == 200
    item_completo = detalhes.get_json()['itens'][0]
    assert item_completo['imagem_base64'].endswith('A' * 100_000)
    assert item_completo['snapshot_produto']['dados_legados'] == 'B' * 100_000


def test_cache_painel_tem_ttl_de_60_segundos(monkeypatch):
    app, _ = _criar_app_admin(monkeypatch)
    agora = [100.0]
    monkeypatch.setattr('app.routes.time.monotonic', lambda: agora[0])
    assert ADMIN_PANEL_CACHE_TTL_SECONDS == 60

    with app.app_context():
        _set_admin_panel_cache(('teste-ttl',), {'valor': 1})
        agora[0] += 59
        assert _get_admin_panel_cache(('teste-ttl',)) == {'valor': 1}
        agora[0] += 2
        assert _get_admin_panel_cache(('teste-ttl',)) is None


def test_cache_painel_e_invalidado_por_movimentacao_de_estoque(monkeypatch):
    app, ids = _criar_app_admin(monkeypatch)
    with app.app_context():
        _set_admin_panel_cache(('dashboard', None, None), {'valor': 1})
        db.session.add(EstoqueMovimento(
            produto_id=ids['produto'],
            cor='Verde',
            tamanho='M',
            quantidade=1,
            tipo='ENTRADA',
            origem='AJUSTE',
        ))
        db.session.commit()
        assert _get_admin_panel_cache(('dashboard', None, None)) is None


def test_indices_de_pedido_sao_criados_com_create_index_if_not_exists(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app = create_app()
    with app.app_context():
        indices = {
            indice['name']
            for indice in inspect(db.engine).get_indexes('pedido')
        }

    assert {
        'ix_pedido_status',
        'ix_pedido_criado_em',
        'ix_pedido_data_pagamento',
        'ix_pedido_usuario_id',
    }.issubset(indices)


def test_respostas_json_maiores_sao_comprimidas_com_gzip(monkeypatch):
    app, _ = _criar_app_admin(monkeypatch)
    app.add_url_rule(
        '/_teste-json-grande',
        view_func=lambda: jsonify({'conteudo': 'x' * 2048}),
    )

    with app.test_client() as client:
        resposta = client.get('/_teste-json-grande', headers={'Accept-Encoding': 'gzip'})

    assert resposta.headers['Content-Encoding'] == 'gzip'
    assert 'Accept-Encoding' in resposta.headers['Vary']
    assert json.loads(gzip.decompress(resposta.data)) == {'conteudo': 'x' * 2048}


def test_cache_do_painel_e_invalidado_apos_alterar_pedido_ou_estoque(monkeypatch):
    app, ids = _criar_app_admin(monkeypatch)
    with app.test_client() as client:
        _login(client)
        assert client.get('/api/admin/dashboard').get_json()['kpis']['total_financeiro_estoque'] == 75
        assert next(
            pedido for pedido in client.get('/api/admin/pedidos').get_json()
            if pedido['id'] == ids['pedido_aberto']
        )['status'] == 'ABERTO'

        with app.app_context():
            produto = db.session.get(Produto, ids['produto'])
            produto.variantes = json.dumps([{
                'cor': 'Verde',
                'tamanhos': [{'nome': 'M', 'estoque': 4, 'preco': 25}],
            }])
            pedido = db.session.get(Pedido, ids['pedido_aberto'])
            pedido.status = 'PAGAMENTO'
            db.session.commit()

        assert client.get('/api/admin/dashboard').get_json()['kpis']['total_financeiro_estoque'] == 100
        assert next(
            pedido for pedido in client.get('/api/admin/pedidos').get_json()
            if pedido['id'] == ids['pedido_aberto']
        )['status'] == 'PAGAMENTO'


def test_dashboard_reutiliza_resultado_em_memoria(monkeypatch):
    app, _ = _criar_app_admin(monkeypatch)
    consultas = []

    def contar_consulta(conn, cursor, statement, parameters, context, executemany):
        consultas.append(statement)

    with app.app_context():
        event.listen(db.engine, 'before_cursor_execute', contar_consulta)
        try:
            with app.test_client() as client:
                _login(client)
                consultas.clear()
                assert client.get('/api/admin/dashboard').status_code == 200
                consultas_primeira_chamada = len(consultas)
                consultas.clear()
                assert client.get('/api/admin/dashboard').status_code == 200
                consultas_segunda_chamada = len(consultas)
        finally:
            event.remove(db.engine, 'before_cursor_execute', contar_consulta)

    assert consultas_segunda_chamada < consultas_primeira_chamada


def test_rotas_do_painel_nao_retorna_sucesso_vazio_quando_nao_autorizado(monkeypatch):
    app, _ = _criar_app_admin(monkeypatch)
    with app.test_client() as client:
        pedidos = client.get('/api/admin/pedidos')
        dashboard = client.get('/api/admin/dashboard')
        detalhes = client.get('/api/admin/pedidos/1')

    assert pedidos.status_code == 403
    assert pedidos.get_json()['sucesso'] is False
    assert dashboard.status_code == 403
    assert dashboard.get_json()['sucesso'] is False
    assert detalhes.status_code == 403
    assert detalhes.get_json()['sucesso'] is False


def test_admin_mostra_estado_de_carregamento_nos_kpis_e_colunas(monkeypatch):
    app, _ = _criar_app_admin(monkeypatch)
    with app.test_client() as client:
        _login(client)
        html = client.get('/admin').get_data(as_text=True)

    assert 'id="kpi-fat" aria-label="Carregando dados"' in html
    assert 'id="dash-count-ABERTO" class="admin-skeleton"' in html
    assert 'id="pedidos-load-error" class="admin-load-error" role="alert" hidden' in html
