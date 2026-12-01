import json

import pytest
from werkzeug.security import generate_password_hash

from app import create_app, db
from app.models import Admin, Pedido, Produto, Usuario


@pytest.fixture
def discounts_app(tmp_path, monkeypatch):
    database_path = tmp_path / 'discounts.sqlite'
    monkeypatch.setenv('DATABASE_URL', f'sqlite:///{database_path.as_posix()}')
    monkeypatch.delenv('MERCADO_PAGO_ACCESS_TOKEN', raising=False)
    app = create_app()
    app.config.update(TESTING=True, MERCADO_PAGO_ACCESS_TOKEN='')
    with app.app_context():
        db.drop_all()
        db.create_all()
        admin = Admin(
            email='discount-admin@leyly.com',
            senha=generate_password_hash('admin-senha'),
            tipo_acesso='admin',
        )
        seller = Admin(
            email='discount-seller@leyly.com',
            senha=generate_password_hash('seller-senha'),
            tipo_acesso='vendedora',
        )
        customer = Usuario(
            nome='Cliente Desconto',
            email='cliente-desconto@leyly.com',
            senha='hash',
            whatsapp='81999999999',
        )
        produto_percentual = Produto(
            codigo='DESC-PCT',
            nome='Produto percentual',
            preco=100,
            etiqueta='TESTE',
            imagem_url='img/produto.jpg',
            variantes=json.dumps([{
                'cor': 'Preto',
                'tamanhos': [
                    {'nome': 'P', 'estoque': 5, 'preco': 100},
                    {'nome': 'M', 'estoque': 5, 'preco': 120},
                ],
            }]),
        )
        produto_fixo = Produto(
            codigo='DESC-FIXO',
            nome='Produto valor fixo',
            preco=200,
            etiqueta='TESTE',
            imagem_url='img/produto.jpg',
            promocao=True,
            variantes=json.dumps([{
                'cor': 'Azul',
                'tamanhos': [{'nome': 'M', 'estoque': 5, 'preco': 200}],
            }]),
        )
        produto_checkout = Produto(
            codigo='DESC-CHECKOUT',
            nome='Produto para checkout',
            preco=500,
            etiqueta='TESTE',
            imagem_url='img/produto.jpg',
            variantes=json.dumps([{
                'cor': 'Verde',
                'tamanhos': [{'nome': 'G', 'estoque': 10, 'preco': 500}],
            }]),
        )
        db.session.add_all([admin, seller, customer, produto_percentual, produto_fixo, produto_checkout])
        db.session.commit()
        ids = {
            'admin': admin.id,
            'seller': seller.id,
            'customer': customer.id,
            'percentual': produto_percentual.id,
            'fixo': produto_fixo.id,
            'checkout': produto_checkout.id,
        }
    yield app, ids
    with app.app_context():
        db.session.remove()
        db.drop_all()


def _login_admin(client, email, password):
    return client.post('/admin/login', data={'email': email, 'senha': password})


def test_admin_aplica_e_remove_descontos_em_lote_com_validacao_e_permissao(discounts_app):
    app, ids = discounts_app
    with app.test_client() as client:
        _login_admin(client, 'discount-admin@leyly.com', 'admin-senha')
        admin_page = client.get('/admin').get_data(as_text=True)
        assert 'Aplicar desconto em lote' in admin_page
        assert 'Selecionar exibidos' in admin_page
        assert admin_page.count('Desenvolvido por') == 1
        assert admin_page.index('id="stock-discount-bulk-bar"') < admin_page.index('id="estoque-busca"')

        resposta = client.post('/api/admin/produtos/desconto', json={
            'produto_ids': [ids['percentual'], ids['fixo']],
            'tipo': 'percentual',
            'valor': 15,
        })
        assert resposta.status_code == 200
        assert resposta.get_json()['quantidade'] == 2

        vitrine = client.get('/').get_data(as_text=True)
        produto_busca = client.get('/api/produtos/buscar?q=DESC-PCT').get_json()[0]
        assert 'De R$ 101,00' in vitrine
        assert 'A partir de R$ 85,85' in vitrine
        assert produto_busca['preco_minimo_original'] == 101
        assert produto_busca['preco_minimo'] == 85.85
        assert produto_busca['variantes'][0]['tamanhos'][0]['preco_original'] == 101
        assert produto_busca['variantes'][0]['tamanhos'][0]['preco'] == 85.85

        resposta_invalida = client.post('/api/admin/produtos/desconto', json={
            'produto_ids': [ids['percentual']],
            'tipo': 'valor',
            'valor': 101,
        })
        assert resposta_invalida.status_code == 400
        assert client.post('/api/admin/produtos/desconto', json={
            'produto_ids': [ids['percentual']],
            'tipo': 'percentual',
            'valor': 100,
        }).status_code == 400

        remover = client.post('/api/admin/produtos/desconto', json={
            'produto_ids': [ids['percentual'], ids['fixo']],
            'remover': True,
        })
        assert remover.status_code == 200
        assert remover.get_json()['quantidade'] == 2

        with app.app_context():
            produto_percentual = db.session.get(Produto, ids['percentual'])
            produto_fixo = db.session.get(Produto, ids['fixo'])
            assert produto_percentual.desconto_ativo is False
            assert produto_percentual.em_promocao is False
            assert produto_fixo.desconto_ativo is False
            assert produto_fixo.em_promocao is True

        desconto_fixo = client.post('/api/admin/produtos/desconto', json={
            'produto_ids': [ids['checkout']],
            'tipo': 'valor',
            'valor': 25,
        })
        assert desconto_fixo.status_code == 200
        with app.app_context():
            produto_checkout = db.session.get(Produto, ids['checkout'])
            assert produto_checkout.preco_minimo == 480

        client.get('/admin/logout')
        _login_admin(client, 'discount-seller@leyly.com', 'seller-senha')
        assert client.post('/api/admin/produtos/desconto', json={
            'produto_ids': [ids['checkout']],
            'tipo': 'percentual',
            'valor': 10,
        }).status_code == 403


def test_carrinho_e_checkout_recalculam_o_preco_com_desconto_no_servidor(discounts_app):
    app, ids = discounts_app
    with app.app_context():
        produto = db.session.get(Produto, ids['checkout'])
        produto.desconto_tipo = 'percentual'
        produto.desconto_valor = 20
        db.session.commit()

    with app.test_client() as client:
        login = client.post('/api/login', json={
            'nome': 'Cliente Desconto',
            'whatsapp': '81999999999',
        })
        assert login.get_json()['sucesso'] is True
        sincronizacao = client.post('/api/carrinho/sync', json={
            'frete_tipo': 'Correios',
            'carrinho': [{
                'id': ids['checkout'],
                'nome': 'Produto para checkout',
                'cor': 'Verde',
                'tamanho': 'G',
                'preco': 1,
                'quantidade': 1,
            }],
        })
        assert sincronizacao.status_code == 200
        item = sincronizacao.get_json()['carrinho'][0]
        assert item['preco_original'] == 505
        assert item['preco'] == 404

        recuperado = client.get('/api/carrinho').get_json()['carrinho'][0]
        assert recuperado['preco_original'] == 505
        assert recuperado['preco'] == 404

        checkout = client.post('/checkout-mercadopago', json={
            'forma_pagamento': 'pix',
            'frete_tipo': 'Correios',
        })
        assert checkout.status_code == 503

    with app.app_context():
        pedido = Pedido.query.one()
        item_salvo = json.loads(pedido.itens)[0]
        assert item_salvo['preco_original'] == 505
        assert item_salvo['preco'] == 404
        assert pedido.valor_total == 404


def test_carrinho_visitante_usa_o_preco_com_desconto(discounts_app):
    app, ids = discounts_app
    with app.app_context():
        produto = db.session.get(Produto, ids['checkout'])
        produto.desconto_tipo = 'valor'
        produto.desconto_valor = 25
        db.session.commit()

    with app.test_client() as client:
        resposta = client.post('/api/carrinho/visitante', json={
            'nome': 'Cliente Visitante',
            'whatsapp': '(81) 9 8888-7777',
            'carrinho': [{
                'id': ids['checkout'],
                'nome': 'Produto para checkout',
                'cor': 'Verde',
                'tamanho': 'G',
                'preco': 1,
                'quantidade': 1,
            }],
        })
    assert resposta.status_code == 200
    item = resposta.get_json()['carrinho'][0]
    assert item['preco_original'] == 505
    assert item['preco'] == 480


def test_vitrine_carrossel_destaca_desconto_e_linka_grade_completa(discounts_app):
    app, ids = discounts_app
    with app.app_context():
        produto = db.session.get(Produto, ids['percentual'])
        produto.desconto_tipo = 'percentual'
        produto.desconto_valor = 15
        db.session.commit()

    with app.test_client() as client:
        vitrine = client.get('/').get_data(as_text=True)
        grade_promocoes = client.get('/?promocoes=1').get_data(as_text=True)

    assert 'id="promotion-carousel-track"' in vitrine
    assert 'aria-label="Desconto de 15 por cento">-15%</span>' in vitrine
    assert 'href="/?promocoes=1#loja">VER MAIS PRODUTOS</a>' in vitrine
    assert 'id="promotion-carousel-track"' not in grade_promocoes
    assert 'Todos os produtos em promoção' in grade_promocoes
    assert 'Produto percentual' in grade_promocoes
    assert 'Produto valor fixo' in grade_promocoes
    assert 'Produto para checkout' not in grade_promocoes
