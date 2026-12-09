import json

from werkzeug.security import generate_password_hash
from sqlalchemy import event

from app import create_app, db
from app.models import Admin, Pedido, Produto, Usuario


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

    assert pedidos.status_code == 403
    assert pedidos.get_json()['sucesso'] is False
    assert dashboard.status_code == 403
    assert dashboard.get_json()['sucesso'] is False


def test_admin_mostra_estado_de_carregamento_nos_kpis_e_colunas(monkeypatch):
    app, _ = _criar_app_admin(monkeypatch)
    with app.test_client() as client:
        _login(client)
        html = client.get('/admin').get_data(as_text=True)

    assert 'id="kpi-fat" aria-label="Carregando dados"' in html
    assert 'id="dash-count-ABERTO" class="admin-skeleton"' in html
    assert 'id="pedidos-load-error" class="admin-load-error" role="alert" hidden' in html
