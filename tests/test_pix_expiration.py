import json
from datetime import datetime, timedelta
from unittest.mock import patch

import requests

from app import create_app, db
from app.models import Pedido, Produto, Usuario
from app.routes import confirmar_pagamento_mercadopago, expirar_pedidos_nao_pagos


def _criar_app_pedido_pix(monkeypatch, status='PAGAMENTO'):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    monkeypatch.setenv('MERCADO_PAGO_ACCESS_TOKEN', 'TEST-TOKEN')
    app = create_app()
    app.config.update(TESTING=True, MERCADO_PAGO_ACCESS_TOKEN='TEST-TOKEN')
    with app.app_context():
        db.drop_all()
        db.create_all()
        usuario = Usuario(
            nome='Cliente Pix',
            email='cliente-pix@leyly.com',
            senha='hash',
            whatsapp='81999999999',
        )
        produto = Produto(
            codigo='PIX-01',
            nome='Produto Pix',
            preco=100,
            etiqueta='TESTE',
            imagem_url='img/produto.jpg',
            variantes=json.dumps([{
                'cor': 'Preto',
                'tamanhos': [{'nome': 'M', 'estoque': 8, 'preco': 100}],
            }]),
        )
        db.session.add_all([usuario, produto])
        db.session.flush()
        pedido = Pedido(
            usuario_id=usuario.id,
            status=status,
            forma_pagamento='MERCADO_PAGO',
            payment_id='123456',
            valor_total=200,
            valor_total_pix=200,
            pix_ativo=True,
            pix_expira_em=datetime.utcnow() - timedelta(minutes=1),
            itens=json.dumps([{
                'id': produto.id,
                'nome': produto.nome,
                'cor': 'Preto',
                'tamanho': 'M',
                'quantidade': 2,
                'preco': 100,
            }]),
        )
        db.session.add(pedido)
        db.session.commit()
        ids = {'pedido': pedido.id, 'usuario': usuario.id, 'produto': produto.id}
    return app, ids


def _login_cliente(client, usuario_id):
    with client.session_transaction() as sessao:
        sessao['_user_id'] = str(usuario_id)
        sessao['_fresh'] = True


def _resposta_mp(status, amount=200):
    class Resposta:
        status_code = 200

        def json(self):
            return {
                'id': '123456',
                'status': status,
                'currency_id': 'BRL',
                'transaction_amount': amount,
                'external_reference': '1',
            }

    return Resposta()


def test_pix_expirado_so_e_finalizado_depois_de_confirmar_cancelamento_remoto(monkeypatch):
    app, ids = _criar_app_pedido_pix(monkeypatch)
    with patch('app.routes.requests.get', return_value=_resposta_mp('pending')) as consultar, \
            patch('app.routes.requests.put', return_value=_resposta_mp('cancelled')) as cancelar:
        with app.app_context():
            assert expirar_pedidos_nao_pagos(pedido_id=ids['pedido']) == 1
            pedido = db.session.get(Pedido, ids['pedido'])
            produto = db.session.get(Produto, ids['produto'])
            estoque = json.loads(produto.variantes)[0]['tamanhos'][0]['estoque']

    assert consultar.call_count == 1
    assert cancelar.call_count == 1
    assert pedido.status == 'EXPIRADO'
    assert pedido.pix_ativo is False
    assert pedido.pix_expirado_em is not None
    assert estoque == 10


def test_pix_aprovado_no_mercado_pago_nunca_e_expirado_nem_devolve_estoque(monkeypatch):
    app, ids = _criar_app_pedido_pix(monkeypatch)
    with patch('app.routes.requests.get', return_value=_resposta_mp('approved')) as consultar, \
            patch('app.routes.requests.put') as cancelar:
        with app.app_context():
            assert expirar_pedidos_nao_pagos(pedido_id=ids['pedido']) == 0
            pedido = db.session.get(Pedido, ids['pedido'])
            produto = db.session.get(Produto, ids['produto'])
            estoque = json.loads(produto.variantes)[0]['tamanhos'][0]['estoque']

    assert consultar.call_count == 1
    cancelar.assert_not_called()
    assert pedido.status == 'PAGO'
    assert pedido.pix_ativo is False
    assert pedido.pix_expirado_em is None
    assert estoque == 8


def test_falha_ao_consultar_mercado_pago_preserva_pedido_qr_e_estoque(monkeypatch):
    app, ids = _criar_app_pedido_pix(monkeypatch)
    with patch(
        'app.routes.requests.get',
        side_effect=requests.exceptions.ConnectionError('indisponível'),
    ), \
            patch('app.routes.requests.put') as cancelar:
        with app.app_context():
            assert expirar_pedidos_nao_pagos(pedido_id=ids['pedido']) == 0
            pedido = db.session.get(Pedido, ids['pedido'])
            produto = db.session.get(Produto, ids['produto'])
            estoque = json.loads(produto.variantes)[0]['tamanhos'][0]['estoque']

    cancelar.assert_not_called()
    assert pedido.status == 'PAGAMENTO'
    assert pedido.pix_ativo is True
    assert pedido.pix_expirado_em is None
    assert estoque == 8


def test_webhook_aprovado_tardio_reativa_pedido_pix_expirado(monkeypatch):
    app, ids = _criar_app_pedido_pix(monkeypatch, status='EXPIRADO')
    with app.app_context():
        pedido = db.session.get(Pedido, ids['pedido'])
        pedido.pix_ativo = False
        pedido.pix_expirado_em = datetime.utcnow()
        produto = db.session.get(Produto, ids['produto'])
        variantes = json.loads(produto.variantes)
        variantes[0]['tamanhos'][0]['estoque'] = 10
        produto.variantes = json.dumps(variantes)
        db.session.commit()

        assert confirmar_pagamento_mercadopago(
            _resposta_mp('approved').json(),
            '123456',
        ) is True
        pedido = db.session.get(Pedido, ids['pedido'])
        produto = db.session.get(Produto, ids['produto'])
        estoque = json.loads(produto.variantes)[0]['tamanhos'][0]['estoque']

    assert pedido.status == 'PAGO'
    assert pedido.pix_ativo is False
    assert pedido.pix_expirado_em is not None
    assert estoque == 8


def test_renovar_pix_cria_novo_pedido_sem_reutilizar_qr_expirado(monkeypatch):
    app, ids = _criar_app_pedido_pix(monkeypatch)
    with app.test_client() as client:
        _login_cliente(client, ids['usuario'])
        with patch('app.routes.requests.get', return_value=_resposta_mp('pending')), \
                patch('app.routes.requests.put', return_value=_resposta_mp('cancelled')):
            resposta = client.post(f"/api/pedidos/{ids['pedido']}/pix/renovar")

    assert resposta.status_code == 200
    dados = resposta.get_json()
    assert dados['sucesso'] is True
    assert dados['pedido_id'] != ids['pedido']
    with app.app_context():
        pedido_antigo = db.session.get(Pedido, ids['pedido'])
        pedido_novo = db.session.get(Pedido, dados['pedido_id'])
        assert pedido_antigo.status == 'EXPIRADO'
        assert pedido_antigo.pix_ativo is False
        assert pedido_novo.status == 'ABERTO'
        assert pedido_novo.payment_id is None
        produto = db.session.get(Produto, ids['produto'])
        assert json.loads(produto.variantes)[0]['tamanhos'][0]['estoque'] == 8
