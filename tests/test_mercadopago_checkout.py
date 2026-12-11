import json
import os
import requests
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import unquote

from sqlalchemy.orm import Session
from werkzeug.security import generate_password_hash

from app import create_app, db
from app.models import Pedido, Produto, ProdutoImagem, Usuario, Visita, EstoqueMovimento


def _mock_criacao_pagamento_pix(mock_sdk):
    criar_pagamento = mock_sdk.return_value.payment.return_value.create
    criar_pagamento.return_value = {
        'status': 201,
        'response': {
            'id': 123,
            'point_of_interaction': {
                'transaction_data': {
                    'qr_code': 'pix-copia-e-cola',
                    'qr_code_base64': 'aW1hZ2Vt',
                },
            },
        },
    }
    return criar_pagamento


def _criar_app_e_usuario(email='teste@leyly.com', senha='123456'):
    os.environ.pop('MERCADO_PAGO_ACCESS_TOKEN', None)
    with patch.dict(os.environ, {'DATABASE_URL': 'sqlite://'}):
        app = create_app()
    app.config['TESTING'] = True
    with app.app_context():
        db.drop_all()
        db.create_all()

        usuario = Usuario(nome='Teste', email=email, senha=generate_password_hash(senha), whatsapp='81999999999')
        db.session.add(usuario)
        db.session.flush()

        produto = Produto(
            codigo='REF-TESTE',
            nome='Produto teste',
            preco=100.0,
            etiqueta='TESTE',
            imagem_url='img/teste.jpg',
            estoque_p=10,
            estoque_m=10,
            estoque_g=10,
            estoque_gg=10,
            variantes=json.dumps([
                {
                    'cor': 'Preto',
                    'tamanhos': [
                        {'nome': 'P', 'estoque': 10, 'preco': 100.0},
                        {'nome': 'M', 'estoque': 10, 'preco': 100.0},
                        {'nome': 'G', 'estoque': 10, 'preco': 100.0},
                        {'nome': 'GG', 'estoque': 10, 'preco': 100.0},
                    ],
                }
            ], ensure_ascii=False),
        )
        db.session.add(produto)
        db.session.flush()

        pedido = Pedido(
            usuario_id=usuario.id,
            status='ABERTO',
            itens=json.dumps([
                {
                    'id': produto.id,
                    'nome': produto.nome,
                    'tamanho': 'P',
                    'cor': 'Preto',
                    'preco': 100.0,
                    'quantidade': 4,
                    'imagem': produto.imagem_url,
                }
            ]),
            valor_total=400.0,
            frete_tipo='Outro',
            endereco='Rua Teste, 123',
            data_atualizacao=datetime.utcnow(),
        )
        db.session.add(pedido)
        nome_usuario = usuario.nome
        whatsapp_usuario = usuario.whatsapp
        db.session.commit()

        return app, nome_usuario, whatsapp_usuario


def test_marcar_pedidos_como_separacao_em_lote_antes_da_impressao():
    app, _, _ = _criar_app_e_usuario()
    with app.app_context():
        primeiro = Pedido.query.one()
        primeiro.status = 'PAGO'
        segundo = Pedido(
            usuario_id=primeiro.usuario_id,
            status='PAGO',
            itens=primeiro.itens,
            valor_total=primeiro.valor_total,
            frete_tipo=primeiro.frete_tipo,
            endereco=primeiro.endereco,
            data_atualizacao=datetime.utcnow(),
        )
        db.session.add(segundo)
        db.session.commit()
        ids = [primeiro.id, segundo.id]

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        resposta = client.post(
            '/api/admin/pedidos/marcar-separacao-em-lote',
            json={'ids': ids},
        )
        resposta_repetida = client.post(
            '/api/admin/pedidos/marcar-separacao-em-lote',
            json={'ids': ids},
        )

    assert resposta.status_code == 200
    dados = resposta.get_json()
    assert dados['sucesso'] is True
    assert [pedido['id'] for pedido in dados['atualizados']] == ids
    assert [pedido['numero_separacao'] for pedido in dados['atualizados']] == [1, 2]
    assert resposta_repetida.get_json()['atualizados'] == dados['atualizados']
    with app.app_context():
        assert [db.session.get(Pedido, pedido_id).status for pedido_id in ids] == ['SEPARACAO', 'SEPARACAO']


def test_marcar_separacao_em_lote_nao_atualiza_se_houver_pedido_nao_pago():
    app, _, _ = _criar_app_e_usuario()
    with app.app_context():
        pago = Pedido.query.one()
        pago.status = 'PAGO'
        pendente = Pedido(
            usuario_id=pago.usuario_id,
            status='PAGAMENTO',
            itens=pago.itens,
            valor_total=pago.valor_total,
            data_atualizacao=datetime.utcnow(),
        )
        db.session.add(pendente)
        db.session.commit()
        ids = [pago.id, pendente.id]

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        resposta = client.post(
            '/api/admin/pedidos/marcar-separacao-em-lote',
            json={'ids': ids},
        )

    assert resposta.status_code == 409
    assert resposta.get_json()['sucesso'] is False
    with app.app_context():
        assert [db.session.get(Pedido, pedido_id).status for pedido_id in ids] == ['PAGO', 'PAGAMENTO']


def test_checkout_cria_pagamento_pix_mercado_pago_e_aguarda_confirmacao():
    app, nome, whatsapp = _criar_app_e_usuario()
    app.config['MERCADO_PAGO_ACCESS_TOKEN'] = 'TEST-TOKEN'
    app.config['PUBLIC_STORE_URL'] = 'https://loja.leyly.com'
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.nome_cliente = 'Mana Store - Nome do Pedido'
        pedido.forma_pagamento = 'FORA_DO_SITE'
        db.session.commit()

    with app.test_client() as client:
        login_response = client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        assert login_response.status_code == 200
        assert login_response.get_json()['sucesso'] is True

        with patch('app.routes.mercadopago.SDK') as mock_sdk:
            criar_pagamento = _mock_criacao_pagamento_pix(mock_sdk)
            resposta_pagamento = criar_pagamento.return_value

            def validar_pedido_persistido(payload):
                with Session(db.engine) as sessao_leitura:
                    pedido_persistido = sessao_leitura.get(Pedido, 1)
                    assert pedido_persistido.status == 'PAGAMENTO'
                    assert pedido_persistido.forma_pagamento == 'MERCADO_PAGO'
                    assert pedido_persistido.valor_total == 404
                    assert json.loads(pedido_persistido.itens)[0]['preco'] == 101.0
                return resposta_pagamento

            criar_pagamento.side_effect = validar_pedido_persistido
            response = client.post('/checkout-mercadopago', json={'frete': 15, 'frete_tipo': 'Excursão'})

        assert response.status_code == 200
        dados = response.get_json()
        assert dados['success'] is True
        assert dados['sucesso'] is True
        assert dados['forma_pagamento'] == 'pix'
        assert dados['pedido_id'] == 1
        assert dados['payment_id'] == 123
        assert dados['qr_code'] == 'pix-copia-e-cola'
        assert dados['qr_code_base64'] == 'aW1hZ2Vt'
        payload_mp = criar_pagamento.call_args.args[0]
        assert payload_mp['external_reference'] == '1'
        assert payload_mp['transaction_amount'] == 414.0
        assert payload_mp['payment_method_id'] == 'pix'
        assert payload_mp['description'] == 'Pedido Leyly #1'
        assert payload_mp['date_of_expiration']
        data_expiracao = datetime.fromisoformat(payload_mp['date_of_expiration'])
        assert payload_mp['date_of_expiration'].endswith('-03:00')
        assert data_expiracao.microsecond % 1000 == 0
        with app.app_context():
            pedido = db.session.get(Pedido, 1)
            prazo_esperado = pedido.ultima_atividade_cliente_em + timedelta(minutes=45)
            prazo_esperado = prazo_esperado.replace(microsecond=(prazo_esperado.microsecond // 1000) * 1000)
            assert data_expiracao.astimezone(timezone.utc).replace(tzinfo=None) == prazo_esperado
        assert payload_mp['payer'] == {'email': 'teste@leyly.com', 'first_name': 'Teste'}
        assert payload_mp['notification_url'] == 'https://loja.leyly.com/api/mercadopago/webhook'
        with app.app_context():
            pedido = Pedido.query.get(1)
            assert pedido.status == 'PAGAMENTO'
            assert pedido.frete_tipo == 'Excursão'
            assert pedido.valor_total == 404
            assert pedido.frete_estimado == 10
            assert pedido.payment_id == '123'
            assert pedido.valor_total_pix == 414
            assert pedido.forma_pagamento == 'MERCADO_PAGO'
            itens_salvos = json.loads(pedido.itens)
            assert len(itens_salvos) == 1
            assert itens_salvos[0]['preco'] == 101.0

        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        pedido_admin = client.get('/api/admin/pedidos').get_json()[0]
        assert pedido_admin['total'] == 404
        assert pedido_admin['total_pedido'] == 414
        assert pedido_admin['forma_pagamento'] == 'MERCADO_PAGO'


def test_checkout_repetido_com_mesma_chave_retorna_o_mesmo_pagamento():
    app, nome, whatsapp = _criar_app_e_usuario()
    app.config['MERCADO_PAGO_ACCESS_TOKEN'] = 'TEST-TOKEN'
    chave_checkout = 'checkout-teste-123456'

    with app.test_client() as client:
        login = client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        assert login.get_json()['sucesso'] is True
        with patch('app.routes.mercadopago.SDK') as mock_sdk:
            criar_pagamento = _mock_criacao_pagamento_pix(mock_sdk)
            primeira = client.post(
                '/checkout-mercadopago',
                json={'forma_pagamento': 'pix', 'frete_tipo': 'Excursão'},
                headers={'Idempotency-Key': chave_checkout},
            )
            repetida = client.post(
                '/checkout-mercadopago',
                json={'forma_pagamento': 'pix', 'frete_tipo': 'Excursão'},
                headers={'Idempotency-Key': chave_checkout},
            )

    assert primeira.status_code == repetida.status_code == 200
    assert primeira.get_json() == repetida.get_json()
    assert criar_pagamento.call_count == 1


def test_checkout_pix_usa_url_forwarded_https_sem_public_store_url():
    app, nome, whatsapp = _criar_app_e_usuario()
    app.config.update(
        MERCADO_PAGO_ACCESS_TOKEN='TEST-TOKEN',
        PUBLIC_STORE_URL='',
        IS_RENDER=True,
    )

    with app.test_client() as client:
        client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        with patch('app.routes.mercadopago.SDK') as mock_sdk:
            criar_pagamento = _mock_criacao_pagamento_pix(mock_sdk)
            resposta = client.post(
                '/checkout-mercadopago',
                json={'frete_tipo': 'Excursão'},
                headers={
                    'X-Forwarded-Proto': 'http',
                    'X-Forwarded-Host': 'loja.leyly.com',
                },
            )

    assert resposta.status_code == 200
    assert criar_pagamento.call_args.args[0]['notification_url'] == (
        'https://loja.leyly.com/api/mercadopago/webhook'
    )


def test_checkout_pix_local_sem_public_store_url_omite_notification_url():
    app, nome, whatsapp = _criar_app_e_usuario()
    app.config.update(
        MERCADO_PAGO_ACCESS_TOKEN='TEST-TOKEN',
        PUBLIC_STORE_URL='',
        IS_RENDER=False,
    )

    with app.test_client() as client:
        client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        with patch('app.routes.mercadopago.SDK') as mock_sdk:
            criar_pagamento = _mock_criacao_pagamento_pix(mock_sdk)
            resposta = client.post(
                '/checkout-mercadopago',
                json={'frete_tipo': 'Excursão'},
            )

    assert resposta.status_code == 200
    assert resposta.get_json()['sucesso'] is True
    assert 'notification_url' not in criar_pagamento.call_args.args[0]


def test_checkout_cartao_persiste_itens_e_total_sem_criar_pagamento_mercado_pago():
    app, nome, whatsapp = _criar_app_e_usuario()
    with app.app_context():
        produto = Produto.query.one()
        produto.variantes = json.dumps([{'cor': 'Preto', 'tamanhos': [
            {'nome': 'P', 'estoque': 6, 'preco': 100.0},
        ]}])
        db.session.commit()

    with app.test_client() as client:
        login = client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        assert login.get_json()['sucesso'] is True

        with patch('app.routes.mercadopago.SDK') as mock_sdk:
            resposta = client.post('/checkout-mercadopago', json={
                'frete_tipo': 'Correios',
                'forma_pagamento': 'cartao',
            })

    dados = resposta.get_json()
    assert resposta.status_code == 200
    assert dados['success'] is True
    assert dados['pedido_id'] == 1
    assert dados['forma_pagamento'] == 'cartao'
    assert dados['url_whatsapp'].startswith('https://wa.me/')
    mensagem_whatsapp = unquote(dados['url_whatsapp'].split('text=', 1)[1])
    assert 'gostaria de finalizar o pedido Leyly #1 no cartão de crédito' in mensagem_whatsapp
    assert 'Produto teste' in mensagem_whatsapp
    assert 'Total do pedido: R$ 404,00' in mensagem_whatsapp
    assert 'aguardando pagamento com cartão' in mensagem_whatsapp
    mock_sdk.assert_not_called()
    with app.app_context():
        pedido = db.session.get(Pedido, 1)
        assert pedido.status == 'ABANDONADO'
        assert pedido.forma_pagamento == 'CARTAO_WHATSAPP'
        itens = json.loads(pedido.itens)
        assert len(itens) == 1
        assert itens[0]['preco'] == 101.0
        assert itens[0]['quantidade'] == 4
        assert pedido.valor_total == 404.0
        assert json.loads(Produto.query.one().variantes)[0]['tamanhos'][0]['estoque'] == 6

    with app.app_context():
        pedido = db.session.get(Pedido, 1)
        pedido.criado_em = datetime.utcnow() - timedelta(minutes=61)
        db.session.commit()

    with app.test_client() as client:
        resposta_resumo = client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        pagina_pedido = client.get('/pedido/1/retorno')
        resumo_pedido = client.get('/api/pedidos/1/resumo').get_json()
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        pedidos_admin = client.get('/api/admin/pedidos').get_json()
        recuperacao = client.post('/api/admin/carrinhos-abandonados/1/recuperar')
        atualizacao_status = client.post('/api/admin/pedidos/atualizar-status', json={
            'id': 1,
            'status': 'ABERTO',
        })
        confirmacao_forma_errada = client.post('/api/admin/pedidos/confirmar-pagamento', json={
            'id': 1,
            'forma_pagamento': 'MERCADO_PAGO',
        })
        confirmacao = client.post('/api/admin/pedidos/confirmar-pagamento', json={
            'id': 1,
            'forma_pagamento': 'CARTAO_WHATSAPP',
        })

    assert resposta_resumo.get_json()['sucesso'] is True
    assert pagina_pedido.status_code == 200
    assert 'Aguardando a confirmação do pagamento com cartão de crédito.' in pagina_pedido.get_data(as_text=True)
    assert 'Enviar pedido para a loja pelo WhatsApp' in pagina_pedido.get_data(as_text=True)
    assert 'href="https://wa.me/5581999475717?text=' in pagina_pedido.get_data(as_text=True)
    assert resumo_pedido['url_whatsapp'].startswith('https://wa.me/5581999475717?text=')
    assert 'pedido Leyly #1 no cartão de crédito' in unquote(resumo_pedido['url_whatsapp'])
    assert pedidos_admin[0]['status'] == 'ABANDONADO'
    assert pedidos_admin[0]['forma_pagamento'] == 'CARTAO_WHATSAPP'
    assert recuperacao.status_code == 409
    assert atualizacao_status.status_code == 409
    assert confirmacao_forma_errada.status_code == 400
    assert confirmacao.status_code == 200
    with app.app_context():
        assert db.session.get(Pedido, 1).status == 'PAGO'
        assert json.loads(Produto.query.one().variantes)[0]['tamanhos'][0]['estoque'] == 6


def test_admin_cancela_cartao_abandonado_e_libera_estoque_reservado():
    app, nome, whatsapp = _criar_app_e_usuario()
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.status = 'ABANDONADO'
        pedido.forma_pagamento = 'CARTAO_WHATSAPP'
        produto = Produto.query.one()
        produto.variantes = json.dumps([{'cor': 'Preto', 'tamanhos': [
            {'nome': 'P', 'estoque': 6, 'preco': 100.0},
        ]}])
        db.session.commit()

    with app.test_client() as client:
        client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        resposta = client.post('/api/admin/pedidos/cancelar', json={'id': 1})
        checkout_cancelado = client.post('/checkout-mercadopago', json={
            'frete_tipo': 'Correios',
            'forma_pagamento': 'cartao',
        })

    assert resposta.status_code == 200
    assert checkout_cancelado.status_code == 409
    with app.app_context():
        assert db.session.get(Pedido, 1).status == 'CANCELADO'
        assert json.loads(Produto.query.one().variantes)[0]['tamanhos'][0]['estoque'] == 10


def test_cancelamento_devolve_estoque_com_cor_tamanho_com_espacos_e_case_diferente():
    app, nome, whatsapp = _criar_app_e_usuario()
    with app.app_context():
        pedido = Pedido.query.one()
        item = json.loads(pedido.itens)[0]
        item['cor'] = ' Preto '
        item['tamanho'] = ' p '
        pedido.itens = json.dumps([item])
        db.session.commit()

    with app.test_client() as client:
        client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        resposta = client.post('/api/admin/pedidos/cancelar', json={'id': 1})

    assert resposta.status_code == 200
    with app.app_context():
        assert db.session.get(Pedido, 1).status == 'CANCELADO'
        assert json.loads(Produto.query.one().variantes)[0]['tamanhos'][0]['estoque'] == 14


def test_cancelamento_nao_bloqueia_quando_produto_ou_variacao_ja_nao_existe():
    app, nome, whatsapp = _criar_app_e_usuario()
    with app.app_context():
        pedido = Pedido.query.one()
        produto_id = Produto.query.one().id
        pedido.itens = json.dumps([
            {
                'id': produto_id,
                'nome': 'Produto teste',
                'cor': 'Bordô',
                'tamanho': 'G',
                'quantidade': 1,
            },
            {
                'id': 999999,
                'nome': 'Produto removido',
                'cor': 'Azul',
                'tamanho': 'M',
                'quantidade': 1,
            },
        ])
        db.session.commit()

    with app.test_client() as client:
        client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        resposta = client.post('/api/admin/pedidos/cancelar', json={'id': 1})

    assert resposta.status_code == 200
    mensagem = resposta.get_json()['mensagem']
    assert 'Pedido cancelado.' in mensagem
    assert 'Produto teste (Bordô, G)' in mensagem
    assert 'Produto removido (Azul, M)' in mensagem
    with app.app_context():
        assert db.session.get(Pedido, 1).status == 'CANCELADO'


def test_checkout_recusa_pedido_com_mais_de_45_minutos_sem_atividade():
    app, nome, whatsapp = _criar_app_e_usuario()
    app.config['MERCADO_PAGO_ACCESS_TOKEN'] = 'TEST-TOKEN'
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.ultima_atividade_cliente_em = datetime.utcnow() - timedelta(minutes=46)
        pedido_id = pedido.id
        db.session.commit()

    with app.test_client() as client:
        client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        with patch('app.routes.mercadopago.SDK') as mock_sdk:
            resposta = client.post('/checkout-mercadopago', json={'frete_tipo': 'Excursão'})

    assert resposta.status_code == 410
    assert resposta.get_json() == {
        'sucesso': False,
        'mensagem': 'Este pedido expirou após 45 minutos sem atividade. Volte à loja para montar uma nova sacola.',
    }
    mock_sdk.assert_not_called()
    with app.app_context():
        assert db.session.get(Pedido, pedido_id).status == 'CANCELADO'


def test_rota_de_retorno_bloqueia_link_expirado():
    app, nome, whatsapp = _criar_app_e_usuario()
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.status = 'PAGAMENTO'
        pedido.ultima_atividade_cliente_em = datetime.utcnow() - timedelta(minutes=46)
        pedido_id = pedido.id
        db.session.commit()

    with app.test_client() as client:
        client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        retorno = client.get(f'/pedido/{pedido_id}/retorno', follow_redirects=True)
        resumo = client.get(f'/api/pedidos/{pedido_id}/resumo')

    assert retorno.status_code == 200
    assert 'Este link de pagamento expirou após 45 minutos sem atividade.' in retorno.get_data(as_text=True)
    assert resumo.get_json()['status'] == 'CANCELADO'


def test_pix_gerado_nao_expira_nem_tem_estoque_cancelado_apos_45_minutos():
    app, nome, whatsapp = _criar_app_e_usuario()
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.status = 'PAGAMENTO'
        pedido.forma_pagamento = 'MERCADO_PAGO'
        pedido.payment_id = '123'
        pedido.frete_estimado = 10
        pedido.valor_total_pix = 410
        pedido.ultima_atividade_cliente_em = datetime.utcnow() - timedelta(minutes=46)
        pedido_id = pedido.id
        db.session.commit()

    with app.test_client() as client:
        client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        retorno = client.get(f'/pedido/{pedido_id}/retorno')
        resumo = client.get(f'/api/pedidos/{pedido_id}/resumo')
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        painel = client.get('/api/admin/pedidos')

    assert retorno.status_code == 200
    assert 'Aguardando a confirmação do pagamento pelo Mercado Pago.' in retorno.get_data(as_text=True)
    assert resumo.get_json()['status'] == 'PAGAMENTO'
    assert painel.status_code == 200
    assert painel.get_json()[0]['total_pedido'] == 400
    with app.app_context():
        assert db.session.get(Pedido, pedido_id).status == 'PAGAMENTO'


def test_vitrine_mostra_preco_com_acrescimo_de_um_porcento():
    app, nome, whatsapp = _criar_app_e_usuario()

    with app.test_client() as client:
        pagina = client.get('/')
        busca = client.get('/api/produtos/buscar?q=Produto')
        busca_repetida = client.get('/api/produtos/buscar?q=Produto')
        client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        carrinho = client.get('/api/carrinho')

    assert pagina.status_code == 200
    assert 'A partir de R$ 101,00' in pagina.get_data(as_text=True)
    produto = busca.get_json()[0]
    assert produto['preco_minimo'] == 101.0
    assert produto['variantes'][0]['tamanhos'][0]['preco'] == 101.0
    assert busca_repetida.get_json()[0]['variantes'][0]['tamanhos'][0]['preco'] == 101.0
    assert carrinho.get_json()['carrinho'][0]['preco'] == 101.0
    with app.app_context():
        assert Produto.query.one().preco == 100.0


def test_vitrine_mantem_galeria_e_detalhes_dentro_do_cartao_com_varias_imagens():
    app, _, _ = _criar_app_e_usuario()
    with app.app_context():
        produto = Produto.query.one()
        produto.imagem_url = 'img/logo.png'
        db.session.add(ProdutoImagem(
            produto_id=produto.id,
            imagem_url='img/logo.png',
            ordem=0,
        ))
        db.session.commit()

    with app.test_client() as client:
        pagina = client.get('/').get_data(as_text=True)

    inicio_cartao = pagina.index('<article class="product-card">')
    fim_cartao = pagina.index('</article>', inicio_cartao)
    cartao = pagina[inicio_cartao:fim_cartao]
    assert 'class="gallery-counter" aria-live="polite">1 / 2' in cartao
    assert 'class="product-info"' in cartao


def test_resumo_do_pedido_so_libera_compartilhamento_apos_confirmacao():
    app, nome, whatsapp = _criar_app_e_usuario()
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.status = 'PAGAMENTO'
        pedido_id = pedido.id
        db.session.commit()

    with app.test_client() as client:
        login = client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        assert login.get_json()['sucesso'] is True

        pagina_pendente = client.get(f'/pedido/{pedido_id}/retorno')
        assert pagina_pendente.status_code == 200
        assert 'Aguardando a confirmação do pagamento pelo Mercado Pago.' in pagina_pendente.get_data(as_text=True)
        assert 'id="whatsappResumo" class="whatsapp-button esconder-na-impressao" href="#" target="_blank" rel="noopener noreferrer" data-abrir-automaticamente="false" hidden' in pagina_pendente.get_data(as_text=True)
        assert '.whatsapp-button[hidden] { display: none; }' in pagina_pendente.get_data(as_text=True)
        assert 'html, body {' in pagina_pendente.get_data(as_text=True)
        assert 'min-height: auto !important;' in pagina_pendente.get_data(as_text=True)
        assert '.items li { display: block !important; break-inside: avoid; page-break-inside: avoid; }' in pagina_pendente.get_data(as_text=True)
        assert '.whatsapp-button, .whatsapp-note, .back-link { display: none !important; }' in pagina_pendente.get_data(as_text=True)
        resumo_pendente = client.get(f'/api/pedidos/{pedido_id}/resumo').get_json()
        assert {
            chave: resumo_pendente[chave]
            for chave in ('sucesso', 'status', 'url_whatsapp')
        } == {
            'sucesso': True,
            'status': 'PAGAMENTO',
            'url_whatsapp': None,
        }

        with app.app_context():
            pedido = db.session.get(Pedido, pedido_id)
            pedido.status = 'PAGO'
            pedido.frete_tipo = 'Excursão'
            pedido.frete_estimado = 10
            pedido.valor_total_pix = 1683.07
            db.session.commit()

        resumo = client.get(f'/api/pedidos/{pedido_id}/resumo').get_json()
        assert resumo['status'] == 'PAGO'
        assert resumo['url_whatsapp'].startswith('https://wa.me/5581999475717?text=')
        assert resumo['pagamento_confirmado'] is True
        assert resumo['resumo']['numero_pedido'] == pedido_id
        assert resumo['resumo']['nome_cliente'] == nome
        assert resumo['resumo']['itens'] == [{
            'descricao': 'Produto teste',
            'referencia': 'REF-TESTE',
            'cor': 'Preto',
            'tamanho': 'P',
            'quantidade': 4,
            'valor_unitario': 100.0,
            'subtotal': 400.0,
        }]
        assert resumo['resumo']['subtotal'] == 400
        assert resumo['resumo']['frete'] == 10
        assert resumo['resumo']['frete_incluido'] is True
        assert resumo['resumo']['desconto'] == 0
        assert resumo['resumo']['total'] == 410
        assert resumo['resumo']['forma_pagamento'] == 'Pix'
        assert resumo['resumo']['numero_whatsapp'] == '5581999475717'
        mensagem = unquote(resumo['url_whatsapp'])
        assert 'pagamento do meu pedido Leyly #1 foi confirmado' in mensagem
        assert 'Comprovante: pagamento aprovado pelo Mercado Pago.' in mensagem
        assert '4x Produto teste (Ref: REF-TESTE) - Cor: Preto - Tam. P - R$ 100,00 cada (R$ 400,00)' in mensagem
        assert 'Excursão: R$ 10,00' in mensagem
        assert 'Total pago: R$ 410,00' in mensagem
        assert 'Status: Pagamento confirmado (Pix)' in mensagem
        assert 'Frete: a combinar (pago à parte)' not in mensagem
        assert 'Total pago: R$ 400,00' not in mensagem

        pagina_pago = client.get(f'/pedido/{pedido_id}/retorno')
        assert pagina_pago.status_code == 200
        assert 'Pagamento confirmado! Obrigado pela compra!' in pagina_pago.get_data(as_text=True)
        assert 'R$ 410,00' in pagina_pago.get_data(as_text=True)
        assert 'Enviar resumo do pedido no WhatsApp' in pagina_pago.get_data(as_text=True)
        assert f'href="{resumo["url_whatsapp"]}"' in pagina_pago.get_data(as_text=True)

        pagina_pago_mercado_pago = client.get(f'/pedido/{pedido_id}/retorno?abrir_whatsapp=1')
        assert 'data-abrir-automaticamente="true"' in pagina_pago_mercado_pago.get_data(as_text=True)

        with app.app_context():
            usuario_alheio = Usuario(
                nome='Outro cliente',
                email='outro@leyly.com',
                senha=generate_password_hash('123456'),
                whatsapp='81988887777',
            )
            db.session.add(usuario_alheio)
            db.session.commit()
        with app.test_client() as cliente_alheio:
            login_alheio = cliente_alheio.post('/api/login', json={
                'nome': 'Outro cliente',
                'whatsapp': '81988887777',
            })
            assert login_alheio.get_json()['sucesso'] is True
            assert cliente_alheio.get(f'/api/pedidos/{pedido_id}/resumo').status_code == 404

        with app.app_context():
            pedido = db.session.get(Pedido, pedido_id)
            pedido.forma_pagamento = 'CARTAO_WHATSAPP'
            db.session.commit()
        resumo_cartao = client.get(f'/api/pedidos/{pedido_id}/resumo').get_json()
        assert resumo_cartao['resumo']['forma_pagamento'] == 'Cartão'
        assert 'Status: Pagamento confirmado (Cartão)' in resumo_cartao['resumo']['mensagem_whatsapp']


def test_checkout_ignora_tipo_de_frete_invalido_e_preserva_opcao_do_pedido():
    app, nome, whatsapp = _criar_app_e_usuario()
    with app.test_client() as client:
        login = client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        assert login.get_json()['sucesso'] is True
        resposta = client.post('/checkout-mercadopago', json={
            'frete': 12.90,
            'frete_tipo': 'Jadlog',
            'forma_pagamento': 'cartao',
        })

    assert resposta.status_code == 200
    assert resposta.get_json()['success'] is True
    with app.app_context():
        pedido = Pedido.query.one()
        assert pedido.status == 'ABANDONADO'
        assert pedido.frete_tipo == 'Outro'
        assert pedido.frete_estimado == 0


def test_checkout_mercadopago_nao_calcula_frete_correios():
    app, nome, whatsapp = _criar_app_e_usuario()
    app.config['MERCADO_PAGO_ACCESS_TOKEN'] = 'TEST-TOKEN'
    with app.test_client() as client:
        login = client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        assert login.get_json()['sucesso'] is True

        with patch('app.routes.mercadopago.SDK') as mock_sdk:
            criar_pagamento = _mock_criacao_pagamento_pix(mock_sdk)
            resposta = client.post('/checkout-mercadopago', json={
                'frete': 25,
                'frete_tipo': 'Correios',
            })

    assert resposta.get_json()['sucesso'] is True
    payload_mp = criar_pagamento.call_args.args[0]
    assert payload_mp['transaction_amount'] == 404.0
    assert payload_mp['payment_method_id'] == 'pix'
    with app.app_context():
        pedido = Pedido.query.one()
        assert pedido.valor_total == 404
        assert pedido.frete_estimado == 0


def test_usuario_sem_minimo_finaliza_checkout_e_reserva_estoque():
    app, nome, whatsapp = _criar_app_e_usuario()
    app.config['MERCADO_PAGO_ACCESS_TOKEN'] = 'TEST-TOKEN'
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.itens = '[]'
        pedido.valor_total = 0
        usuario = Usuario.query.one()
        usuario.pedido_sem_minimo = True
        db.session.commit()

    with app.test_client() as client:
        login = client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        assert login.get_json()['sucesso'] is True
        sincronizacao = client.post('/api/carrinho/sync', json={
            'frete_tipo': 'Retirada em Surubim',
            'carrinho': [{
                'id': 1,
                'nome': 'Produto teste',
                'tamanho': 'P',
                'cor': 'Preto',
                'preco': 100.0,
                'quantidade': 2,
            }],
        })
        assert sincronizacao.get_json()['sucesso'] is True

        with patch('app.routes.mercadopago.SDK') as mock_sdk:
            criar_pagamento = _mock_criacao_pagamento_pix(mock_sdk)
            checkout = client.post('/checkout-mercadopago', json={
                'frete_tipo': 'Retirada em Surubim',
            })

    assert checkout.status_code == 200
    assert checkout.get_json()['sucesso'] is True
    assert criar_pagamento.call_args.args[0]['transaction_amount'] == 202.0
    with app.app_context():
        pedido = Pedido.query.one()
        produto = Produto.query.one()
        assert pedido.status == 'PAGAMENTO'
        assert json.loads(pedido.itens)[0]['quantidade'] == 2
        assert next(
            tamanho['estoque']
            for variante in json.loads(produto.variantes)
            for tamanho in variante['tamanhos']
            if tamanho['nome'] == 'P'
        ) == 8


def test_usuario_sem_minimo_especial_finaliza_sem_mercado_pago_abaixo_do_minimo():
    app, nome, whatsapp = _criar_app_e_usuario()
    app.config['MERCADO_PAGO_ACCESS_TOKEN'] = 'TEST-TOKEN'
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.itens = '[]'
        pedido.valor_total = 0
        usuario = Usuario.query.one()
        usuario.pedido_sem_minimo = True
        usuario.cliente_especial = True
        db.session.commit()

    with app.test_client() as client:
        login = client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        assert login.get_json()['sucesso'] is True
        sincronizacao = client.post('/api/carrinho/sync', json={
            'frete_tipo': 'Retirada em Surubim',
            'carrinho': [{
                'id': 1,
                'nome': 'Produto teste',
                'tamanho': 'P',
                'cor': 'Preto',
                'preco': 100.0,
                'quantidade': 1,
            }],
        })
        assert sincronizacao.get_json()['sucesso'] is True
        with patch('app.routes.mercadopago.SDK') as mock_sdk:
            checkout = client.post('/checkout-mercadopago', json={
                'forma_pagamento': 'pix',
                'frete_tipo': 'Retirada em Surubim',
            })

    assert checkout.get_json() == {
        'success': True,
        'pedido_id': 1,
        'forma_pagamento': 'especial',
    }
    mock_sdk.assert_not_called()
    with app.app_context():
        pedido = Pedido.query.one()
        produto = Produto.query.one()
        assert pedido.status == 'PAGO'
        assert pedido.forma_pagamento == 'FORA_DO_SITE'
        assert pedido.data_pagamento is not None
        assert json.loads(pedido.itens)[0]['quantidade'] == 1
        assert next(
            tamanho['estoque']
            for variante in json.loads(produto.variantes)
            for tamanho in variante['tamanhos']
            if tamanho['nome'] == 'P'
        ) == 9


def test_estoque_registra_historico_de_pedido_e_ajuste_admin():
    app, nome, whatsapp = _criar_app_e_usuario()
    with app.test_client() as client:
        login = client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        assert login.get_json()['sucesso'] is True

        resposta_sync = client.post('/api/carrinho/sync', json={
            'frete': 15,
            'frete_tipo': 'Excursão',
            'carrinho': [{
                'id': 1,
                'nome': 'Produto teste',
                'tamanho': 'P',
                'cor': 'Preto',
                'quantidade': 2,
                'preco': 100.0,
                'imagem': 'img/teste.jpg',
            }],
        })
        assert resposta_sync.status_code == 200
        assert resposta_sync.get_json()['sucesso'] is True

        admin_login = client.post('/admin/login', data={'email': 'admin@leyly.com', 'senha': 'admin123'})
        assert admin_login.status_code == 302

        ajuste = client.post('/api/admin/produtos/atualizar', json={'id': 1, 'p': 12})
        assert ajuste.status_code == 200
        assert ajuste.get_json()['sucesso'] is True

    with app.app_context():
        historico = EstoqueMovimento.query.order_by(EstoqueMovimento.data_movimento.desc()).all()
        assert any(mov.origem == 'PEDIDO' and mov.tipo == 'SAIDA' and mov.quantidade == 2 for mov in historico)
        assert any(mov.origem == 'AJUSTE_ADMIN' and mov.tipo == 'ENTRADA' and mov.tamanho == 'P' and mov.quantidade == 2 for mov in historico)


def test_sync_carrinho_identifica_item_sem_estoque_para_remocao():
    app, nome, whatsapp = _criar_app_e_usuario()
    with app.test_client() as client:
        login = client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        assert login.get_json()['sucesso'] is True

        resposta = client.post('/api/carrinho/sync', json={
            'carrinho': [{
                'id': 1,
                'nome': 'Produto teste',
                'tamanho': 'P',
                'cor': 'Preto',
                'preco': 100.0,
                'quantidade': 15,
            }],
        })

    assert resposta.status_code == 409
    dados = resposta.get_json()
    assert 'Restam 14 unidades' in dados['mensagem']
    assert dados['item_indisponivel'] == {
        'id': 1,
        'nome': 'Produto teste',
        'cor': 'Preto',
        'tamanho': 'P',
    }


def test_checkout_sem_token_mercado_pago_nao_altera_pedido():
    app, nome, whatsapp = _criar_app_e_usuario()

    with app.test_client() as client:
        login = client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        assert login.get_json()['sucesso'] is True
        resposta = client.post('/checkout-mercadopago', json={
            'frete': 10,
            'frete_tipo': 'Excursão',
        })

    assert resposta.status_code == 503
    assert 'MERCADO_PAGO_ACCESS_TOKEN' in resposta.get_json()['mensagem']
    with app.app_context():
        assert Pedido.query.one().status == 'ABERTO'


def test_checkout_com_token_de_producao_inicializa_sdk():
    app, nome, whatsapp = _criar_app_e_usuario()
    app.config['MERCADO_PAGO_ACCESS_TOKEN'] = 'APP_USR-token-producao'

    with app.test_client() as client:
        login = client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        assert login.get_json()['sucesso'] is True
        with patch('app.routes.mercadopago.SDK') as mock_sdk:
            criar_pagamento = _mock_criacao_pagamento_pix(mock_sdk)
            resposta = client.post('/checkout-mercadopago', json={
                'frete': 0,
                'frete_tipo': 'Retirada em Surubim',
            })

    assert resposta.get_json()['qr_code'] == 'pix-copia-e-cola'
    mock_sdk.assert_called_once_with('APP_USR-token-producao')


def test_webhook_confirma_pagamento_aprovado_validado_no_mercado_pago():
    app, _, _ = _criar_app_e_usuario()
    app.config['MERCADO_PAGO_ACCESS_TOKEN'] = 'APP_USR-token-producao'
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.status = 'PAGAMENTO'
        pedido.forma_pagamento = 'FORA_DO_SITE'
        pedido.frete_tipo = 'Correios'
        pedido.frete_estimado = 10
        db.session.commit()

    with app.test_client() as client:
        with patch('app.routes.requests.get') as mock_get:
            mock_get.return_value.status_code = 200
            mock_get.return_value.json.return_value = {
                'status': 'approved',
                'currency_id': 'BRL',
                'transaction_amount': 400.0,
                'external_reference': '1',
            }
            respostas = [
                client.post('/api/mercadopago/webhook', json={
                    'type': 'payment',
                    'data': {'id': '123'},
                }),
                client.post('/api/mercadopago/webhook?topic=payment&id=123'),
                client.post('/api/mercadopago/webhook?type=payment&data.id=123'),
                client.post('/api/mercadopago/webhook', json={
                    'topic': 'payment',
                    'id': '123',
                }),
            ]

    assert all(resposta.status_code == 200 for resposta in respostas)
    assert mock_get.call_count == len(respostas)
    mock_get.assert_called_with(
        'https://api.mercadopago.com/v1/payments/123',
        headers={'Authorization': 'Bearer APP_USR-token-producao'},
        timeout=5,
    )
    with app.app_context():
        pedido = Pedido.query.one()
        assert pedido.status == 'PAGO'
        assert pedido.forma_pagamento == 'MERCADO_PAGO'
        assert pedido.payment_id == '123'
        assert pedido.numero_separacao == 1
        assert pedido.data_pagamento is not None


def test_admin_verifica_pagamento_pix_e_confirma_pedido():
    app, nome, whatsapp = _criar_app_e_usuario()
    app.config['MERCADO_PAGO_ACCESS_TOKEN'] = 'APP_USR-token-producao'
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.status = 'PAGAMENTO'
        pedido.forma_pagamento = 'MERCADO_PAGO'
        pedido.payment_id = '123'
        pedido.valor_total_pix = 410
        pedido.frete_estimado = 10
        db.session.commit()

    with app.test_client() as client:
        client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        with patch('app.routes.requests.get') as mock_get:
            mock_get.return_value.status_code = 200
            mock_get.return_value.json.return_value = {
                'status': 'approved',
                'currency_id': 'BRL',
                'transaction_amount': 410,
                'external_reference': '1',
            }
            resposta = client.post('/api/admin/pedidos/1/verificar-pagamento')

    assert resposta.status_code == 200
    assert resposta.get_json()['aprovado'] is True
    mock_get.assert_called_once_with(
        'https://api.mercadopago.com/v1/payments/123',
        headers={'Authorization': 'Bearer APP_USR-token-producao'},
        timeout=5,
    )
    with app.app_context():
        pedido = db.session.get(Pedido, 1)
        assert pedido.status == 'PAGO'
        assert pedido.data_pagamento is not None


def test_webhook_ignora_id_pagamento_invalido_sem_consultar_api():
    app, _, _ = _criar_app_e_usuario()
    app.config['MERCADO_PAGO_ACCESS_TOKEN'] = 'APP_USR-token-producao'

    with app.test_client() as client:
        with patch('app.routes.requests.get') as mock_get:
            resposta = client.post('/api/mercadopago/webhook', json={'data': {'id': '../pedido/1'}})

    assert resposta.status_code == 200
    assert resposta.get_json() == {'status': 'received'}
    mock_get.assert_not_called()
    with app.app_context():
        assert Pedido.query.one().status == 'ABERTO'


def test_webhook_retorna_200_quando_mercado_pago_esta_indisponivel():
    app, _, _ = _criar_app_e_usuario()
    app.config['MERCADO_PAGO_ACCESS_TOKEN'] = 'APP_USR-token-producao'

    with app.test_client() as client:
        with patch('app.routes.requests.get', side_effect=requests.Timeout('timeout')):
            resposta = client.post(
                '/api/mercadopago/webhook',
                json={'type': 'payment', 'data': {'id': '123'}},
            )

    assert resposta.status_code == 200
    assert resposta.get_json() == {'status': 'received'}
    with app.app_context():
        assert Pedido.query.one().status == 'ABERTO'


def test_webhook_nao_confirma_pagamento_com_valor_divergente():
    app, _, _ = _criar_app_e_usuario()
    app.config['MERCADO_PAGO_ACCESS_TOKEN'] = 'APP_USR-token-producao'
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.status = 'PAGAMENTO'
        pedido.frete_tipo = 'Excursão'
        pedido.frete_estimado = 10
        db.session.commit()

    with app.test_client() as client:
        with patch('app.routes.requests.get') as mock_get:
            mock_get.return_value.status_code = 200
            mock_get.return_value.json.return_value = {
                'status': 'approved',
                'currency_id': 'BRL',
                'transaction_amount': 400.0,
                'external_reference': '1',
            }
            resposta = client.post('/api/mercadopago/webhook', json={'data': {'id': '123'}})

    assert resposta.status_code == 200
    with app.app_context():
        assert Pedido.query.one().status == 'PAGAMENTO'


def test_webhook_confirma_excursao_com_taxa_incluida_no_pagamento():
    app, _, _ = _criar_app_e_usuario()
    app.config['MERCADO_PAGO_ACCESS_TOKEN'] = 'APP_USR-token-producao'
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.status = 'PAGAMENTO'
        pedido.frete_tipo = 'Excursão'
        pedido.frete_estimado = 10
        db.session.commit()

    with app.test_client() as client:
        with patch('app.routes.requests.get') as mock_get:
            mock_get.return_value.status_code = 200
            mock_get.return_value.json.return_value = {
                'status': 'approved',
                'currency_id': 'BRL',
                'transaction_amount': 410.0,
                'external_reference': '1',
            }
            resposta = client.post('/api/mercadopago/webhook', json={'data': {'id': '124'}})

    assert resposta.status_code == 200
    with app.app_context():
        assert Pedido.query.one().status == 'PAGO'


def test_checkout_usa_carrinho_sincronizado_sem_adicionar_frete():
    app, nome, whatsapp = _criar_app_e_usuario()
    app.config['MERCADO_PAGO_ACCESS_TOKEN'] = 'TEST-TOKEN'
    with app.app_context():
        pedido = Pedido.query.one()
        itens = json.loads(pedido.itens)
        itens[0]['quantidade'] = 3
        pedido.itens = json.dumps(itens)
        Produto.query.one().variantes = json.dumps([{'cor': 'Preto', 'tamanhos': [
            {'nome': 'P', 'estoque': 10, 'preco': 100.0},
        ]}])
        db.session.commit()

    with app.test_client() as client:
        login = client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        assert login.get_json()['sucesso'] is True

        carrinho = client.get('/api/carrinho').get_json()['carrinho']
        carrinho[0]['quantidade'] = 4
        sincronizacao = client.post('/api/carrinho/sync', json={
            'carrinho': carrinho,
            'frete': 10,
            'frete_tipo': 'Excursão',
        })
        with patch('app.routes.mercadopago.SDK') as mock_sdk:
            criar_pagamento = _mock_criacao_pagamento_pix(mock_sdk)
            checkout = client.post('/checkout-mercadopago', json={
                'frete': 10,
                'frete_tipo': 'Excursão',
            })

    assert sincronizacao.get_json()['sucesso'] is True, sincronizacao.get_json()
    assert checkout.get_json()['sucesso'] is True
    assert checkout.get_json()['qr_code'] == 'pix-copia-e-cola'
    assert criar_pagamento.call_args.args[0]['transaction_amount'] == 414.0


def test_checkout_pix_finaliza_sem_informar_frete():
    app, nome, whatsapp = _criar_app_e_usuario()
    app.config['MERCADO_PAGO_ACCESS_TOKEN'] = 'TEST-TOKEN'

    with app.test_client() as client:
        client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        with patch('app.routes.mercadopago.SDK') as mock_sdk:
            criar_pagamento = _mock_criacao_pagamento_pix(mock_sdk)
            resposta = client.post('/checkout-mercadopago', json={})

    assert resposta.status_code == 200
    assert resposta.get_json()['sucesso'] is True
    assert criar_pagamento.call_args.args[0]['transaction_amount'] == 404.0
    with app.app_context():
        pedido = Pedido.query.one()
        assert pedido.status == 'PAGAMENTO'
        assert pedido.frete_tipo == 'Outro'
        assert pedido.frete_estimado == 0
        assert pedido.valor_total_pix == 404


def test_taxa_excursao_e_consistente_no_pix_resumo_whatsapp_admin_e_pdf():
    app, nome, whatsapp = _criar_app_e_usuario()
    app.config['MERCADO_PAGO_ACCESS_TOKEN'] = 'TEST-TOKEN'
    with app.app_context():
        produto = Produto.query.one()
        variantes = json.loads(produto.variantes)
        variantes[0]['tamanhos'][0]['preco'] = 85.0
        produto.variantes = json.dumps(variantes)
        pedido = Pedido.query.one()
        pedido.itens = json.dumps([{
            'id': produto.id,
            'nome': produto.nome,
            'tamanho': 'P',
            'cor': 'Preto',
            'preco': 85.85,
            'quantidade': 4,
        }])
        pedido.valor_total = 343.40
        pedido.frete_tipo = 'Outro'
        pedido.frete_estimado = 0
        pedido_id = pedido.id
        db.session.commit()

    with app.test_client() as client:
        login = client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        assert login.get_json()['sucesso'] is True

        for tipo_frete, taxa_esperada in (
            ('Excursão', 10),
            ('Excursão', 10),
            ('Retirada em Surubim', 0),
            ('Excursão', 10),
        ):
            itens = client.get('/api/carrinho').get_json()['carrinho']
            sincronizacao = client.post('/api/carrinho/sync', json={
                'carrinho': itens,
                'frete_tipo': tipo_frete,
            })
            assert sincronizacao.get_json()['sucesso'] is True
            with app.app_context():
                pedido = db.session.get(Pedido, pedido_id)
                assert pedido.frete_tipo == tipo_frete
                assert pedido.frete_estimado == taxa_esperada
                assert pedido.valor_total == 343.40

        with patch('app.routes.mercadopago.SDK') as mock_sdk:
            criar_pagamento = _mock_criacao_pagamento_pix(mock_sdk)
            checkout = client.post('/checkout-mercadopago', json={
                'frete_tipo': 'Excursão',
                'forma_pagamento': 'pix',
            })
        assert checkout.get_json()['sucesso'] is True
        assert criar_pagamento.call_args.args[0]['transaction_amount'] == 353.40

        with app.app_context():
            pedido = db.session.get(Pedido, pedido_id)
            assert pedido.valor_total == 343.40
            assert pedido.frete_estimado == 10
            assert pedido.valor_total_pix == 353.40
            pedido.status = 'PAGO'
            pedido.data_pagamento = datetime.utcnow()
            db.session.commit()

        resumo = client.get(f'/api/pedidos/{pedido_id}/resumo').get_json()['resumo']
        assert resumo['subtotal'] == 343.40
        assert resumo['frete'] == 10
        assert resumo['tipo_frete'] == 'Excursão'
        assert resumo['frete_incluido'] is True
        assert resumo['total'] == 353.40
        assert 'Excursão: R$ 10,00' in resumo['mensagem_whatsapp']
        assert 'Total pago: R$ 353,40' in resumo['mensagem_whatsapp']

        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        pedido_admin = client.get('/api/admin/pedidos').get_json()[0]
        assert pedido_admin['total'] == 343.40
        assert pedido_admin['taxa_excursao'] == 10
        assert pedido_admin['total_pedido'] == 353.40
        impressao = client.get(f'/admin/pedidos/imprimir-lote?ids={pedido_id}')
        html_impressao = impressao.get_data(as_text=True)
        assert impressao.status_code == 200
        assert 'Subtotal dos produtos:</strong> R$ 343,40' in html_impressao
        assert '<strong>Excursão:</strong> R$ 10,00' in html_impressao
        assert 'Total da compra: R$ 353,40' in html_impressao


def test_compras_pausadas_bloqueiam_reserva_e_checkout():
    app, nome, whatsapp = _criar_app_e_usuario()
    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        pausa = client.post('/api/admin/compras', json={'ativas': False})
        assert pausa.get_json() == {'sucesso': True, 'ativas': False}

        login = client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        assert login.get_json()['sucesso'] is True
        reserva = client.post('/api/carrinho/sync', json={'carrinho': []})
        checkout = client.post('/checkout-infinitepay', json={'frete_tipo': 'Excursão'})
        pagina = client.get('/').get_data(as_text=True)
        reabertura = client.post('/api/admin/compras', json={'ativas': True})

    assert reserva.status_code == 409
    assert checkout.status_code == 409
    assert reserva.get_json()['sucesso'] is False
    assert checkout.get_json()['sucesso'] is False
    assert 'CATÁLOGO inativo temporariamente' in pagina
    assert '<section class="hero-section" aria-label="Banner principal">' in pagina
    assert '<section class="category-palette"' not in pagina
    assert '<main id="loja"' not in pagina
    assert 'ALTA RENTABILIDADE PARA SEU NEGÓCIO' not in pagina
    assert reabertura.get_json() == {'sucesso': True, 'ativas': True}
    with app.app_context():
        assert Pedido.query.one().status == 'ABERTO'


def test_cliente_inclui_observacao_sem_cep_ou_selecao_de_frete():
    app, nome, whatsapp = _criar_app_e_usuario()
    app.config['MERCADO_PAGO_ACCESS_TOKEN'] = 'APP_USR-token'
    observacao = 'Separar as peças por tamanho.'

    with app.test_client() as client:
        login = client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        assert login.get_json()['sucesso'] is True
        pagina = client.get('/').get_data(as_text=True)
        assert 'id="observacaoPedido"' in pagina
        assert 'id="imageZoomDialog"' in pagina
        assert 'id="cepInput"' not in pagina
        assert 'Consultar CEP' not in pagina
        assert 'id="checkoutShippingType"' in pagina
        assert 'id="cepInput"' not in pagina
        assert 'Frete/envio será combinado à parte, se necessário.' in pagina

        salvar_observacao = client.post('/api/carrinho/observacao', json={'observacao': observacao})
        assert salvar_observacao.get_json()['sucesso'] is True
        carrinho = client.get('/api/carrinho').get_json()
        assert carrinho['observacao'] == observacao

        with patch('app.routes.mercadopago.SDK') as mock_sdk:
            _mock_criacao_pagamento_pix(mock_sdk)
            checkout = client.post('/checkout-mercadopago', json={
                'observacao': observacao,
            })

    assert checkout.get_json()['sucesso'] is True
    assert checkout.get_json()['qr_code'] == 'pix-copia-e-cola'
    with app.app_context():
        pedido = Pedido.query.one()
        assert pedido.status == 'PAGAMENTO'
        assert pedido.frete_tipo == 'Outro'
        assert pedido.observacao == observacao
        assert pedido.frete_estimado == 0


def test_carrinho_inativo_expirado_nao_pode_finalizar_checkout_apos_logout_login():
    app, nome, whatsapp = _criar_app_e_usuario()
    app.config['MERCADO_PAGO_ACCESS_TOKEN'] = 'TEST-TOKEN'
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.criado_em = datetime.utcnow() - timedelta(minutes=61)
        pedido.ultima_atividade_cliente_em = datetime.utcnow() - timedelta(minutes=46)
        produto = Produto.query.one()
        produto.variantes = json.dumps([{'cor': 'Preto', 'tamanhos': [
            {'nome': 'P', 'estoque': 6, 'preco': 100.0},
        ]}])
        db.session.commit()

    with app.test_client() as client:
        login = client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        assert login.get_json()['sucesso'] is True
        client.get('/')

        sacola_expirada = client.get('/api/carrinho').get_json()
        assert sacola_expirada['status'] == 'CANCELADO'
        assert sacola_expirada['carrinho'][0]['quantidade'] == 4
        with app.app_context():
            assert json.loads(Produto.query.one().variantes)[0]['tamanhos'][0]['estoque'] == 10

        client.get('/logout')
        login_novamente = client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        assert login_novamente.get_json()['sucesso'] is True
        client.get('/')
        sacola_restaurada = client.get('/api/carrinho').get_json()
        assert sacola_restaurada['status'] == 'CANCELADO'
        assert sacola_restaurada['carrinho'][0]['quantidade'] == 4
        with app.app_context():
            assert json.loads(Produto.query.one().variantes)[0]['tamanhos'][0]['estoque'] == 10

        with patch('app.routes.mercadopago.SDK') as mock_sdk:
            checkout = client.post('/checkout-mercadopago', json={'frete': 0, 'frete_tipo': 'Excursão'})
        mock_sdk.assert_not_called()

    assert checkout.status_code == 410
    assert checkout.get_json()['sucesso'] is False
    assert checkout.get_json()['mensagem'] == 'Este pedido expirou após 45 minutos sem atividade. Volte à loja para montar uma nova sacola.'
    with app.app_context():
        assert Pedido.query.one().status == 'CANCELADO'
        assert json.loads(Produto.query.one().variantes)[0]['tamanhos'][0]['estoque'] == 10


def test_sync_carrinho_expirado_cria_pedido_novo_e_retorna_id():
    app, nome, whatsapp = _criar_app_e_usuario()
    with app.app_context():
        pedido_expirado = Pedido.query.one()
        pedido_expirado_id = pedido_expirado.id
        pedido_expirado.criado_em = datetime.utcnow() - timedelta(minutes=61)
        pedido_expirado.ultima_atividade_cliente_em = datetime.utcnow() - timedelta(minutes=46)
        produto = Produto.query.one()
        grade = json.loads(produto.variantes)
        grade[0]['tamanhos'][0]['estoque'] = 6
        produto.variantes = json.dumps(grade)
        db.session.commit()

    with app.test_client() as client:
        login = client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        assert login.get_json()['sucesso'] is True
        resposta = client.post('/api/carrinho/sync', json={
            'pedido_id': pedido_expirado_id,
            'frete_tipo': 'Correios',
            'carrinho': [{
                'id': 1,
                'nome': 'Produto teste',
                'cor': 'Preto',
                'tamanho': 'M',
                'quantidade': 2,
            }],
        })

    dados = resposta.get_json()
    assert resposta.status_code == 200
    assert dados['sucesso'] is True
    assert dados['pedido_id'] != pedido_expirado_id
    with app.app_context():
        pedido_expirado = db.session.get(Pedido, pedido_expirado_id)
        pedido_novo = db.session.get(Pedido, dados['pedido_id'])
        produto = Produto.query.one()
        grade = json.loads(produto.variantes)
        assert pedido_expirado.status == 'CANCELADO'
        assert pedido_novo.status == 'ABERTO'
        assert pedido_novo.criado_em > pedido_expirado.criado_em
        assert json.loads(pedido_novo.itens)[0]['tamanho'] == 'M'
        assert grade[0]['tamanhos'][0]['estoque'] == 10
        assert grade[0]['tamanhos'][1]['estoque'] == 8


def test_carrinho_com_atividade_recente_nao_e_abandonado_aos_45_minutos():
    app, nome, whatsapp = _criar_app_e_usuario()
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.criado_em = datetime.utcnow() - timedelta(minutes=120)
        pedido.ultima_atividade_cliente_em = datetime.utcnow() - timedelta(minutes=44)
        db.session.commit()

    with app.test_client() as client:
        client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        sacola = client.get('/api/carrinho').get_json()

    assert sacola['status'] == 'ABERTO'
    with app.app_context():
        assert Pedido.query.one().status == 'ABERTO'


def test_restauracao_automatica_nao_renova_inatividade_do_pedido():
    app, nome, whatsapp = _criar_app_e_usuario()
    with app.app_context():
        pedido = Pedido.query.one()
        atividade_original = datetime.utcnow() - timedelta(minutes=40)
        pedido.ultima_atividade_cliente_em = atividade_original
        pedido.data_atualizacao = atividade_original
        pedido_id = pedido.id
        db.session.commit()

    with app.test_client() as client:
        login = client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        assert login.get_json()['sucesso'] is True
        resposta = client.post('/api/carrinho/sync', json={
            'pedido_id': pedido_id,
            'frete_tipo': 'Excursão',
            'frete': 10,
            'atividade_cliente': False,
            'carrinho': [{
                'id': 1,
                'nome': 'Produto teste',
                'tamanho': 'P',
                'cor': 'Preto',
                'quantidade': 4,
            }],
        })

    assert resposta.status_code == 200
    with app.app_context():
        pedido = db.session.get(Pedido, pedido_id)
        assert pedido.ultima_atividade_cliente_em == atividade_original
        assert pedido.data_atualizacao > atividade_original


def test_checkout_de_carrinho_abandonado_recusa_estoque_indisponivel():
    app, nome, whatsapp = _criar_app_e_usuario()
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.status = 'ABANDONADO'
        produto = Produto.query.one()
        produto.variantes = json.dumps([{'cor': 'Preto', 'tamanhos': [
            {'nome': 'P', 'estoque': 3, 'preco': 100.0},
        ]}])
        db.session.commit()

    with app.test_client() as client:
        client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        resposta = client.post('/checkout-infinitepay', json={'frete': 0, 'frete_tipo': 'Excursão'})

    assert resposta.status_code == 409
    assert resposta.get_json()['sucesso'] is False
    assert 'Estoque insuficiente' in resposta.get_json()['mensagem']
    with app.app_context():
        assert Pedido.query.one().status == 'ABANDONADO'
        assert json.loads(Produto.query.one().variantes)[0]['tamanhos'][0]['estoque'] == 3


def test_admin_lista_e_recupera_carrinho_abandonado_reservando_estoque():
    app, _, _ = _criar_app_e_usuario()
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.status = 'ABANDONADO'
        produto = Produto.query.one()
        produto.variantes = json.dumps([{'cor': 'Preto', 'tamanhos': [
            {'nome': 'P', 'estoque': 10, 'preco': 100.0},
        ]}])
        db.session.commit()
        pedido_id = pedido.id

    with app.test_client() as client:
        sem_autorizacao = client.get('/api/admin/carrinhos-abandonados')
        assert sem_autorizacao.status_code == 403
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True

        pagina_admin = client.get('/admin')
        assert pagina_admin.status_code == 200
        pagina_admin_html = pagina_admin.get_data(as_text=True)
        assert 'Carrinhos abandonados' in pagina_admin_html
        assert 'id="buscar-carrinho-abandonado"' in pagina_admin_html
        assert 'id="carrinhos-abandonados-contagem"' in pagina_admin_html
        assert 'abandoned-cart-table' in pagina_admin_html

        lista = client.get('/api/admin/carrinhos-abandonados')
        assert lista.status_code == 200
        carrinhos = lista.get_json()['carrinhos']
        assert len(carrinhos) == 1
        assert carrinhos[0]['id'] == pedido_id
        assert carrinhos[0]['cliente'] == 'Teste'
        assert carrinhos[0]['itens'][0]['quantidade'] == 4

        recuperacao = client.post(f'/api/admin/carrinhos-abandonados/{pedido_id}/recuperar')
        assert recuperacao.status_code == 200
        assert recuperacao.get_json()['sucesso'] is True
        assert client.get('/api/admin/carrinhos-abandonados').get_json()['carrinhos'] == []

    with app.app_context():
        assert db.session.get(Pedido, pedido_id).status == 'PAGAMENTO'
        assert json.loads(Produto.query.one().variantes)[0]['tamanhos'][0]['estoque'] == 6


def test_admin_recuperacao_de_carrinho_abandonado_preserva_estoque_se_insuficiente():
    app, _, _ = _criar_app_e_usuario()
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.status = 'ABANDONADO'
        produto = Produto.query.one()
        produto.variantes = json.dumps([{'cor': 'Preto', 'tamanhos': [
            {'nome': 'P', 'estoque': 3, 'preco': 100.0},
        ]}])
        db.session.commit()
        pedido_id = pedido.id

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        resposta = client.post(f'/api/admin/carrinhos-abandonados/{pedido_id}/recuperar')

    assert resposta.status_code == 409
    assert 'Estoque insuficiente' in resposta.get_json()['mensagem']
    with app.app_context():
        assert db.session.get(Pedido, pedido_id).status == 'ABANDONADO'
        assert json.loads(Produto.query.one().variantes)[0]['tamanhos'][0]['estoque'] == 3


def test_admin_importa_itens_colados_no_pedido_e_salva_com_preco_atual():
    app, _, _ = _criar_app_e_usuario()
    itens_colados = [
        ('490', 'Macaquinho cruzado nas costas', 'Azul marinho', 'M'),
        ('465', 'Conjunto short e top', 'Azul marinho', 'G'),
        ('471', 'Conjunto calça e top', 'Verde militar', 'G'),
        ('471', 'Conjunto calça e top', 'Preto', 'M'),
        ('508', 'Macacão ombro só', 'Açaí', 'M'),
        ('508', 'Macacão ombro só', 'Marrom', 'M'),
        ('480', 'Macaquinho frente única', 'Telha', 'M'),
        ('514', 'Macaquinho com manga detalhe nas costas', 'Roxo', 'M'),
        ('511', 'Macaquinho com manga', 'Cacau', 'M'),
        ('515', 'Macaquinho com bolso', 'Vinho', 'M'),
        ('465', 'Conjunto short e top', 'Cacau', 'G'),
        ('507', 'Macacão gola alta', 'Vinho', 'G'),
        ('507', 'Macacão gola alta', 'Açaí', 'M'),
        ('507', 'Macacão gola alta', 'Azul marinho', 'M'),
    ]
    with app.app_context():
        produto_antigo = Produto.query.one()
        produto_antigo.variantes = json.dumps([
            {'cor': 'Preto', 'tamanhos': [{'nome': 'P', 'estoque': 6, 'preco': 100.0}]},
        ], ensure_ascii=False)
        produtos_por_referencia = {}
        for referencia, nome, cor, tamanho in itens_colados:
            if referencia not in produtos_por_referencia:
                produtos_por_referencia[referencia] = {
                    'nome': nome,
                    'variantes': {},
                }
            produtos_por_referencia[referencia]['variantes'].setdefault(cor, []).append(tamanho)
        for referencia, dados_produto in produtos_por_referencia.items():
            variantes = [
                {
                    'cor': cor,
                    'tamanhos': [
                        {'nome': tamanho, 'estoque': 10, 'preco': 100.0}
                        for tamanho in tamanhos
                    ],
                }
                for cor, tamanhos in dados_produto['variantes'].items()
            ]
            db.session.add(Produto(
                codigo=referencia,
                nome=dados_produto['nome'],
                preco=100.0,
                etiqueta='TESTE',
                imagem_url='img/teste.jpg',
                variantes=json.dumps(variantes, ensure_ascii=False),
            ))
        db.session.commit()
        pedido_id = Pedido.query.one().id

    lista_colada = '\n'.join(
        f'- 1 × {nome} · REF {referencia} · {cor} / {tamanho} — preço histórico indisponível'
        for referencia, nome, cor, tamanho in itens_colados
    )
    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        pagina_admin = client.get('/admin').get_data(as_text=True)
        formato_invalido = client.post('/api/admin/pedidos/editar', json={
            'id': pedido_id,
            'itens_texto': '- 1 × Produto teste · REF 999 · Azul marinho / M — preço histórico indisponível',
        })
        resposta = client.post('/api/admin/pedidos/editar', json={
            'id': pedido_id,
            'itens_texto': lista_colada,
        })

    assert 'id="editar-pedido-itens-colados"' in pagina_admin
    assert 'salvarEdicaoPedido(true)' in pagina_admin
    assert formato_invalido.status_code == 400
    assert 'Linha 1' in formato_invalido.get_json()['mensagem']
    assert resposta.status_code == 200
    with app.app_context():
        pedido = db.session.get(Pedido, pedido_id)
        itens = json.loads(pedido.itens)
        assert len(itens) == len(itens_colados) == 14
        assert all(item['quantidade'] == 1 and item['preco'] == 101 for item in itens)
        assert pedido.valor_total == 1414
        assert json.loads(Produto.query.filter_by(codigo='REF-TESTE').one().variantes)[0]['tamanhos'][0]['estoque'] == 10
        for referencia, _, cor, tamanho in itens_colados:
            produto = Produto.query.filter_by(codigo=referencia).one()
            variante = next(variante for variante in json.loads(produto.variantes) if variante['cor'] == cor)
            estoque = next(item['estoque'] for item in variante['tamanhos'] if item['nome'] == tamanho)
            assert estoque == 9


def test_admin_edita_pedido_e_cancela_devolvendo_estoque():
    app, _, _ = _criar_app_e_usuario()
    with app.app_context():
        pedido = Pedido.query.one()
        produto = Produto.query.one()
        pedido.frete_estimado = 15
        pedido.valor_total_pix = 1683.07
        produto.imagem_url = 'img/logo.png'
        produto.variantes = json.dumps([{'cor': 'Preto', 'tamanhos': [
            {'nome': 'P', 'estoque': 6, 'preco': 100.0},
        ]}])
        pedido_id = pedido.id
        produto_id = produto.id
        db.session.commit()

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        pagina_admin = client.get('/admin').get_data(as_text=True)
        assert 'id="buscar-pedido"' in pagina_admin
        assert 'filtrarPedidosPorNumero(this.value)' in pagina_admin
        assert 'id="editar-pedido-nome-cliente"' in pagina_admin
        assert 'id="editar-pedido-observacao"' in pagina_admin
        assert 'id="editar-pedido-produto"' in pagina_admin
        assert 'id="editar-pedido-cor"' in pagina_admin
        assert 'id="editar-pedido-tamanho"' in pagina_admin
        assert 'adicionarItemEdicaoPedido()' in pagina_admin
        assert 'removerItemEdicaoPedido(indice)' in pagina_admin
        assert 'id="imprimir-pedidos-selecionados"' in pagina_admin
        assert 'id="detalhe-whatsapp-pedido"' in pagina_admin
        assert 'id="batchPrintArea"' in pagina_admin
        assert 'order-card-number' in pagina_admin
        assert "p.forma_pagamento === 'CARTAO_WHATSAPP'" in pagina_admin
        assert 'dash-count-CARTAO' in pagina_admin
        assert 'dash-col-CARTAO' in pagina_admin
        assert 'exp-count-CARTAO' in pagina_admin
        assert 'exp-col-CARTAO' in pagina_admin
        assert 'cardsDashboard.CARTAO.push(cardHtml(false))' in pagina_admin
        assert 'cardsExpedicao.CARTAO.push(cardHtml(true))' in pagina_admin
        assert 'card-payment">(Cartão)</span>' in pagina_admin
        assert 'order-card-contact' in pagina_admin
        assert 'data-order-action="details"' in pagina_admin
        assert 'print-product-image' in pagina_admin
        assert 'Quantidade total de itens:' in pagina_admin
        assert 'onclick="imprimirResumoPedido()"' in pagina_admin
        assert 'body.order-detail-print-active #printArea' in pagina_admin
        assert 'window.print();' in pagina_admin
        assert '@page { margin: 18mm 12mm 12mm; }' in pagina_admin
        assert '.print-order tr { break-inside: avoid-page; page-break-inside: avoid; }' in pagina_admin
        resposta_pedidos = client.get('/api/admin/pedidos')
        assert resposta_pedidos.headers['Cache-Control'] == 'private, no-store'
        pedidos_admin = resposta_pedidos.get_json()
        assert pedidos_admin[0]['itens'][0]['imagem_url'].endswith('/static/img/logo.png')
        assert pedidos_admin[0]['total_pedido'] == 400

        estoque_insuficiente = client.post('/api/admin/pedidos/editar', json={
            'id': pedido_id,
            'quantidades': [20],
        })
        assert estoque_insuficiente.status_code == 409
        with app.app_context():
            assert json.loads(Pedido.query.one().itens)[0]['quantidade'] == 4
            assert json.loads(Produto.query.one().variantes)[0]['tamanhos'][0]['estoque'] == 6

        edicao = client.post('/api/admin/pedidos/editar', json={
            'id': pedido_id,
            'nome_cliente': 'Mana Store - Filial Centro',
            'observacao': 'Separar em embalagem presente.',
            'endereco': 'Rua Nova, 25 - Centro, Recife/PE - CEP: 50000000',
            'frete_tipo': 'Correios',
            'quantidades': [5],
        })
        assert edicao.status_code == 200
        assert edicao.get_json()['total'] == 505
        assert edicao.get_json()['total_pedido'] == 505
        with app.app_context():
            pedido_atualizado = Pedido.query.one()
            produto_atualizado = db.session.get(Produto, produto_id)
            assert pedido_atualizado.nome_cliente == 'Mana Store - Filial Centro'
            assert pedido_atualizado.observacao == 'Separar em embalagem presente.'
            assert pedido_atualizado.endereco == 'Rua Nova, 25 - Centro, Recife/PE - CEP: 50000000'
            assert pedido_atualizado.frete_tipo == 'Correios'
            assert pedido_atualizado.frete_estimado == 15
            assert pedido_atualizado.valor_total_pix == 1683.07
            assert json.loads(pedido_atualizado.itens)[0]['quantidade'] == 5
            assert json.loads(produto_atualizado.variantes)[0]['tamanhos'][0]['estoque'] == 5

        pedido_admin = client.get('/api/admin/pedidos').get_json()[0]
        assert pedido_admin['cliente'] == 'Mana Store - Filial Centro'
        assert pedido_admin['observacao'] == 'Separar em embalagem presente.'
        assert pedido_admin['total_pedido'] == 505

        cancelamento = client.post('/api/admin/pedidos/cancelar', json={'id': pedido_id})
        assert cancelamento.status_code == 200
        assert cancelamento.get_json()['sucesso'] is True
        cancelamento_duplicado = client.post('/api/admin/pedidos/cancelar', json={'id': pedido_id})
        assert cancelamento_duplicado.status_code == 409
        reativacao = client.post('/api/admin/pedidos/atualizar-status', json={
            'id': pedido_id,
            'status': 'SEPARACAO',
        })
        assert reativacao.status_code == 409

    with app.app_context():
        assert Pedido.query.one().status == 'CANCELADO'
        assert json.loads(db.session.get(Produto, produto_id).variantes)[0]['tamanhos'][0]['estoque'] == 10


def test_api_admin_pedidos_numera_somente_pedidos_pagos_sem_lacunas(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    app, _, _ = _criar_app_e_usuario()
    with app.app_context():
        pedido_existente = Pedido.query.one()
        usuario_id = pedido_existente.usuario_id
        pedido_existente.id = 20
        pedido_existente.status = 'PAGO'
        pedido_existente.numero_separacao = 9
        pedido_existente.data_pagamento = datetime(2026, 10, 7, 12)
        db.session.flush()
        db.session.add(Pedido(
            id=3,
            usuario_id=usuario_id,
            status='PAGO',
            numero_separacao=25,
            data_pagamento=datetime(2026, 10, 8, 12),
        ))
        db.session.add(Pedido(id=11, usuario_id=usuario_id, status='PAGAMENTO'))
        db.session.add(Pedido(id=14, usuario_id=usuario_id, status='CANCELADO', numero_separacao=4))
        db.session.commit()

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        pedidos = client.get('/api/admin/pedidos').get_json()

    numeros_por_id = {pedido['id']: pedido['numero_separacao'] for pedido in pedidos}
    assert numeros_por_id == {3: 2, 11: None, 14: None, 20: 1}


def test_lista_separacao_preserva_sequencia_existente_e_numera_nova_movimentacao():
    app, _, _ = _criar_app_e_usuario()
    with app.app_context():
        pedido_existente = Pedido.query.one()
        pedido_existente.id = 20
        pedido_existente.status = 'SEPARACAO'
        pedido_existente.numero_separacao = 1
        db.session.flush()
        pedido_pago = Pedido(
            id=3,
            usuario_id=pedido_existente.usuario_id,
            status='PAGO',
            numero_separacao=2,
            itens=pedido_existente.itens,
            valor_total=pedido_existente.valor_total,
            frete_tipo=pedido_existente.frete_tipo,
        )
        db.session.add(pedido_pago)
        db.session.commit()

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        resposta = client.post('/api/admin/pedidos/atualizar-status', json={
            'id': 3,
            'status': 'SEPARACAO',
        })
        assert resposta.status_code == 200

        pedidos = client.get('/api/admin/pedidos').get_json()

    separados = sorted(
        (pedido for pedido in pedidos if pedido['status'] == 'SEPARACAO'),
        key=lambda pedido: pedido['numero_separacao'],
        reverse=True,
    )
    assert [pedido['numero_separacao'] for pedido in separados] == [2, 1]


def test_cliente_especial_pix_nao_usa_mercado_pago_e_e_marcado_como_pago():
    app, nome, whatsapp = _criar_app_e_usuario()
    app.config['MERCADO_PAGO_ACCESS_TOKEN'] = 'TEST-TOKEN'
    with app.app_context():
        usuario = Usuario.query.one()
        usuario.cliente_especial = True
        db.session.commit()

    with app.test_client() as client:
        login = client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        assert login.get_json()['sucesso'] is True

        with patch('app.routes.mercadopago.SDK') as mock_sdk:
            resposta = client.post('/checkout-mercadopago', json={
                'forma_pagamento': 'pix',
                'frete_tipo': 'Excursão',
            })
        assert resposta.status_code == 200
        payload = resposta.get_json()
        assert payload == {
            'success': True,
            'pedido_id': 1,
            'forma_pagamento': 'especial',
        }
        mock_sdk.assert_not_called()

        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        pedidos = client.get('/api/admin/pedidos').get_json()

    assert pedidos[0]['status'] == 'PAGO'
    assert pedidos[0]['forma_pagamento'] == 'FORA_DO_SITE'
    with app.app_context():
        pedido = Pedido.query.one()
        assert pedido.status == 'PAGO'
        assert pedido.forma_pagamento == 'FORA_DO_SITE'
        assert pedido.data_pagamento is not None


def test_cliente_especial_nao_processa_cartao_e_e_marcado_como_pago():
    app, nome, whatsapp = _criar_app_e_usuario()
    with app.app_context():
        usuario = Usuario.query.one()
        usuario.cliente_especial = True
        db.session.commit()

    with app.test_client() as client:
        login = client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        assert login.get_json()['sucesso'] is True

        resposta = client.post('/checkout-mercadopago', json={
            'forma_pagamento': 'cartao',
            'frete_tipo': 'Excursão',
        })

        assert resposta.status_code == 200
        dados = resposta.get_json()
        assert dados['success'] is True
        assert dados['pedido_id'] == 1
        assert dados['forma_pagamento'] == 'especial'
        retorno = client.get('/pedido/1/retorno')
        assert retorno.status_code == 200
        assert 'Pedido registrado como pago fora do site.' in retorno.get_data(as_text=True)

    with app.app_context():
        pedido = db.session.get(Pedido, 1)
        assert pedido.status == 'PAGO'
        assert pedido.forma_pagamento == 'FORA_DO_SITE'
        assert pedido.data_pagamento is not None


def test_admin_nao_marca_pedido_pago_sem_confirmacao_do_mercado_pago():
    app, _, _ = _criar_app_e_usuario()
    with app.app_context():
        pedido_id = Pedido.query.one().id

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        resposta = client.post('/api/admin/pedidos/atualizar-status', json={
            'id': pedido_id,
            'status': 'PAGO',
        })

    assert resposta.status_code == 409
    assert 'Mercado Pago' in resposta.get_json()['mensagem']
    with app.app_context():
        assert db.session.get(Pedido, pedido_id).status == 'ABERTO'


def test_admin_lista_e_confirma_pagamento_de_pedido_pendente():
    app, _, _ = _criar_app_e_usuario()
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.status = 'PENDENTE'
        pedido_id = pedido.id
        db.session.commit()

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True

        pedidos = client.get('/api/admin/pedidos').get_json()
        pedido_listado = next(pedido for pedido in pedidos if pedido['id'] == pedido_id)
        assert pedido_listado['status'] == 'PENDENTE'

        confirmacao = client.post('/api/admin/pedidos/confirmar-pagamento', json={
            'id': pedido_id,
            'forma_pagamento': 'FORA_DO_SITE',
        })

    assert confirmacao.status_code == 200
    with app.app_context():
        pedido = db.session.get(Pedido, pedido_id)
        assert pedido.status == 'PAGO'
        assert pedido.forma_pagamento == 'FORA_DO_SITE'
        assert pedido.data_pagamento is not None


def test_admin_confirma_pagamento_de_carrinho_recuperado_e_pedido_segue_para_separacao():
    for forma_pagamento in ('MERCADO_PAGO', 'FORA_DO_SITE', 'CARTAO_WHATSAPP'):
        app, _, _ = _criar_app_e_usuario()
        with app.app_context():
            pedido = Pedido.query.one()
            pedido.status = 'ABANDONADO'
            produto = Produto.query.one()
            produto.variantes = json.dumps([{'cor': 'Preto', 'tamanhos': [
                {'nome': 'P', 'estoque': 10, 'preco': 100.0},
            ]}])
            db.session.commit()
            pedido_id = pedido.id

        with app.test_client() as client:
            with client.session_transaction() as sessao:
                sessao['admin_logado'] = True

            recuperacao = client.post(f'/api/admin/carrinhos-abandonados/{pedido_id}/recuperar')
            assert recuperacao.status_code == 200
            confirmacao = client.post('/api/admin/pedidos/confirmar-pagamento', json={
                'id': pedido_id,
                'forma_pagamento': forma_pagamento,
            })
            assert confirmacao.status_code == 200
            assert confirmacao.get_json()['sucesso'] is True

            with app.app_context():
                pedido = db.session.get(Pedido, pedido_id)
                assert pedido.status == 'PAGO'
                assert pedido.forma_pagamento == forma_pagamento
                assert pedido.data_pagamento is not None
                assert pedido.numero_separacao is not None

            separacao = client.post('/api/admin/pedidos/atualizar-status', json={
                'id': pedido_id,
                'status': 'SEPARACAO',
            })
            assert separacao.status_code == 200

            pedidos = client.get('/api/admin/pedidos').get_json()
            pedido_atualizado = next(pedido for pedido in pedidos if pedido['id'] == pedido_id)
            assert pedido_atualizado['status'] == 'SEPARACAO'
            assert pedido_atualizado['forma_pagamento'] == forma_pagamento


def test_admin_confirmar_pagamento_exige_um_pedido_nao_pago():
    app, _, _ = _criar_app_e_usuario()
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.status = 'PAGO'
        pedido_id = pedido.id
        db.session.commit()

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        resposta = client.post('/api/admin/pedidos/confirmar-pagamento', json={
            'id': pedido_id,
            'forma_pagamento': 'FORA_DO_SITE',
        })

    assert resposta.status_code == 409
    with app.app_context():
        pedido = db.session.get(Pedido, pedido_id)
        assert pedido.status == 'PAGO'
        assert pedido.forma_pagamento == 'MERCADO_PAGO'


def test_admin_nao_avanca_pedido_sem_confirmacao_do_pagamento():
    app, _, _ = _criar_app_e_usuario()
    with app.app_context():
        pedido_id = Pedido.query.one().id

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        resposta = client.post('/api/admin/pedidos/atualizar-status', json={
            'id': pedido_id,
            'status': 'SEPARACAO',
        })

    assert resposta.status_code == 409
    assert 'confirmação do pagamento' in resposta.get_json()['mensagem']
    with app.app_context():
        assert db.session.get(Pedido, pedido_id).status == 'ABERTO'


def test_admin_move_pedido_pago_para_separacao():
    app, _, _ = _criar_app_e_usuario()
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.status = 'PAGO'
        pedido.valor_total = 400
        pedido_id = pedido.id
        db.session.commit()

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        resposta = client.post('/api/admin/pedidos/atualizar-status', json={
            'id': pedido_id,
            'status': 'SEPARACAO',
        })

    assert resposta.status_code == 200
    with app.app_context():
        assert db.session.get(Pedido, pedido_id).status == 'SEPARACAO'


def test_dashboard_e_relatorios_filtram_dados_pelo_periodo():
    app, _, _ = _criar_app_e_usuario()
    hoje = datetime.utcnow()
    inicio = (hoje - timedelta(days=30)).date()
    fim = hoje.date()
    with app.app_context():
        pedido_pago = Pedido.query.one()
        produto = Produto.query.one()
        pedido_pago.status = 'PAGO'
        pedido_pago.data_atualizacao = hoje - timedelta(days=10)
        pedido_pago.valor_total = 400
        pedido_historico = Pedido(
            usuario_id=pedido_pago.usuario_id,
            status='PAGO',
            itens=json.dumps([{'id': produto.id, 'nome': produto.nome, 'preco': 100, 'quantidade': 2, 'tamanho': 'P'}]),
            valor_total=200,
            data_atualizacao=hoje - timedelta(days=45),
        )
        pedido_enviado = Pedido(
            usuario_id=pedido_pago.usuario_id,
            status='ENVIADO',
            itens=json.dumps([{'id': produto.id, 'nome': produto.nome, 'preco': 250, 'quantidade': 1, 'tamanho': 'P'}]),
            valor_total=250,
            data_atualizacao=hoje - timedelta(days=2),
        )
        pedido_aberto = Pedido(
            usuario_id=pedido_pago.usuario_id,
            status='PAGAMENTO',
            itens=json.dumps([{'id': produto.id, 'nome': produto.nome, 'preco': 100, 'quantidade': 4, 'tamanho': 'P'}]),
            valor_total=400,
            data_atualizacao=hoje,
        )
        pedido_abandonado = Pedido(
            usuario_id=pedido_pago.usuario_id,
            status='ABANDONADO',
            itens=json.dumps([{'id': produto.id, 'nome': produto.nome, 'preco': 100, 'quantidade': 1, 'tamanho': 'P'}]),
            valor_total=75,
            data_atualizacao=hoje - timedelta(days=5),
        )
        db.session.add_all([
            pedido_historico,
            pedido_enviado,
            pedido_aberto,
            pedido_abandonado,
            Visita(data_visita=hoje - timedelta(days=3)),
            Visita(data_visita=hoje - timedelta(days=45)),
        ])
        db.session.commit()

    query = f'?inicio={inicio.isoformat()}&fim={fim.isoformat()}'
    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        dashboard = client.get(f'/api/admin/dashboard{query}').get_json()
        relatorios = client.get(f'/api/admin/relatorios{query}').get_json()
        marketing = client.get(f'/api/admin/marketing{query}').get_json()
        marketing_resumo = client.get(f'/api/admin/marketing{query}&resumo=1').get_json()
        pedidos_dashboard = client.get(f'/api/admin/pedidos{query}').get_json()

    assert dashboard['kpis']['faturamento'] == 650
    assert dashboard['kpis']['pecas_vendidas'] == 5
    assert dashboard['kpis']['valor_perdido'] == 75
    assert dashboard['atuais']['pedidos_abertos'] == 1
    assert sum(relatorios['acessos']) == 1
    assert sum(relatorios['vendas']) == 2
    assert marketing['funil'] == {'visitas': 1, 'iniciados': 4, 'pagos': 2}
    assert marketing_resumo['funil'] == marketing['funil']
    assert marketing_resumo['top_abandonados'] == marketing['top_abandonados']
    assert marketing_resumo['usuarios'] == []
    assert marketing['usuarios']
    assert sum(pedido['no_periodo'] for pedido in pedidos_dashboard) == 4
    assert any(pedido['status'] == 'PAGO' and pedido['total'] == 400 and pedido['no_periodo'] for pedido in pedidos_dashboard)
    assert any(pedido['status'] == 'PAGO' and pedido['total'] == 200 and not pedido['no_periodo'] for pedido in pedidos_dashboard)


def test_faturamento_filtra_pela_data_de_pagamento_estavel():
    app, _, _ = _criar_app_e_usuario()
    agora = datetime.utcnow()
    with app.app_context():
        pedido_antigo = Pedido.query.one()
        produto = Produto.query.one()
        pedido_antigo.status = 'CONCLUIDO'
        pedido_antigo.data_pagamento = agora - timedelta(days=45)
        pedido_antigo.data_atualizacao = agora
        pedido_novo = Pedido(
            usuario_id=pedido_antigo.usuario_id,
            status='PAGO',
            itens=json.dumps([{'id': produto.id, 'nome': produto.nome, 'preco': 100, 'quantidade': 2, 'tamanho': 'P'}]),
            valor_total=200,
            data_pagamento=agora - timedelta(days=10),
            data_atualizacao=agora,
        )
        db.session.add(pedido_novo)
        db.session.commit()

    inicio = (agora - timedelta(days=30)).date().isoformat()
    fim = agora.date().isoformat()
    query = f'?inicio={inicio}&fim={fim}'
    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        dashboard = client.get(f'/api/admin/dashboard{query}').get_json()
        relatorios = client.get(f'/api/admin/relatorios{query}').get_json()
        pedidos = client.get(f'/api/admin/pedidos{query}').get_json()

    assert dashboard['kpis']['faturamento'] == 200
    assert sum(relatorios['vendas']) == 1
    assert sum(pedido['no_periodo'] for pedido in pedidos) == 1


def test_filtros_do_painel_usam_dias_e_horarios_de_recife():
    app, _, _ = _criar_app_e_usuario()
    with app.app_context():
        pedido_base = Pedido.query.one()
        usuario_id = pedido_base.usuario_id
        produto = Produto.query.one()
        pedido_base.status = 'PAGO'
        pedido_base.data_atualizacao = datetime(2026, 10, 9, 12)
        pedidos_pagamento = [
            (datetime(2026, 10, 7, 2, 59, 59), 100.0),
            (datetime(2026, 10, 7, 3), 200.0),
            (datetime(2026, 10, 9, 2, 59, 59), 300.0),
            (datetime(2026, 10, 9, 3), 400.0),
        ]
        pedidos = [
            Pedido(
                usuario_id=usuario_id,
                status='PAGO',
                itens=json.dumps([{
                    'id': produto.id, 'nome': produto.nome, 'preco': valor, 'quantidade': 1, 'tamanho': 'P'
                }]),
                valor_total=valor,
                data_pagamento=data_pagamento,
                data_atualizacao=datetime(2026, 10, 5),
            )
            for data_pagamento, valor in pedidos_pagamento
        ]
        pedido_abandonado_fora_periodo = Pedido(
            usuario_id=usuario_id,
            status='ABANDONADO',
            itens=json.dumps([{'id': produto.id, 'nome': produto.nome, 'preco': 100, 'quantidade': 10, 'tamanho': 'P'}]),
            valor_total=100,
            data_atualizacao=datetime(2026, 10, 7, 2, 59, 59),
        )
        pedido_abandonado_no_periodo = Pedido(
            usuario_id=usuario_id,
            status='ABANDONADO',
            itens=json.dumps([{'id': produto.id, 'nome': produto.nome, 'preco': 20, 'quantidade': 1, 'tamanho': 'P'}]),
            valor_total=20,
            data_atualizacao=datetime(2026, 10, 9, 2, 59, 59),
        )
        db.session.add_all([
            *pedidos,
            pedido_abandonado_fora_periodo,
            pedido_abandonado_no_periodo,
            Visita(data_visita=datetime(2026, 10, 7, 2, 59, 59)),
            Visita(data_visita=datetime(2026, 10, 7, 3)),
            Visita(data_visita=datetime(2026, 10, 9, 2, 59, 59)),
            Visita(data_visita=datetime(2026, 10, 9, 3)),
        ])
        db.session.commit()
        ids_pedidos_pagamento = [pedido.id for pedido in pedidos]

    query = '?inicio=2026-10-07&fim=2026-10-08'
    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        dashboard = client.get(f'/api/admin/dashboard{query}').get_json()
        relatorios = client.get(f'/api/admin/relatorios{query}').get_json()
        marketing = client.get(f'/api/admin/marketing{query}').get_json()
        pedidos_lista = client.get(f'/api/admin/pedidos{query}').get_json()

    assert dashboard['kpis']['faturamento'] == 500
    assert dashboard['kpis']['valor_perdido'] == 20
    assert dashboard['kpis']['total_financeiro_estoque'] == 4000
    assert relatorios['labels'] == ['07/10', '08/10']
    assert relatorios['acessos'] == [1, 1]
    assert relatorios['vendas'] == [1, 1]
    assert marketing['funil']['pagos'] == 2
    assert marketing['top_abandonados'] == [{'nome': 'Produto teste', 'qtd': 1}]
    pedidos_por_id = {pedido['id']: pedido for pedido in pedidos_lista}
    assert [pedidos_por_id[pedido_id]['no_periodo'] for pedido_id in ids_pedidos_pagamento] == [False, True, True, False]


def test_filtro_periodo_rejeita_datas_invertidas():
    app, _, _ = _criar_app_e_usuario()
    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        resposta = client.get('/api/admin/dashboard?inicio=2026-10-20&fim=2026-10-01')

    assert resposta.status_code == 400
    assert 'posterior' in resposta.get_json()['mensagem']


def test_superfrete_emite_etiqueta_e_salva_envio_para_reimpressao():
    app, _, _ = _criar_app_e_usuario()
    app.config['SUPERFRETE_TOKEN'] = 'token-superfrete-teste'
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.status = 'SEPARACAO'
        pedido.endereco = 'Rua de Teste, Bairro Centro - Recife/PE - CEP: 50.000-000'
        pedido.frete_tipo = 'Correios'
        pedido_id = pedido.id
        db.session.commit()

    enderecos = [{
        'name': 'Loja Leyly', 'postal_code': '55750000', 'address': 'Rua da Loja',
        'number': '10', 'district': 'Centro', 'city': 'Surubim', 'state_abbr': 'PE',
        'is_primary': True,
    }]
    via_cep = {'logradouro': 'Rua de Teste', 'bairro': 'Centro', 'localidade': 'Recife', 'uf': 'PE'}
    cotacoes = [{'id': 1, 'name': 'PAC', 'price': 12.5}, {'id': 2, 'name': 'SEDEX', 'price': 20.0}]
    carrinho = {'id': 'sf-order-123'}
    checkout = {'success': True, 'purchase': {'orders': [
        {'id': 'sf-order-123', 'tracking': 'BR123456789', 'print': {'url': 'https://superfrete.test/label.pdf'}},
    ]}}

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        with patch('app.routes.requests.get') as mock_get, patch('app.routes.requests.post') as mock_post:
            mock_get.side_effect = [
                SimpleNamespace(ok=True, json=lambda: via_cep),
                SimpleNamespace(ok=True, json=lambda: enderecos),
            ]
            mock_post.side_effect = [
                SimpleNamespace(ok=True, status_code=200, json=lambda: cotacoes),
                SimpleNamespace(ok=True, status_code=201, json=lambda: carrinho),
                SimpleNamespace(ok=True, status_code=200, json=lambda: checkout),
            ]
            resposta = client.post(f'/api/admin/gerar-etiqueta/{pedido_id}')

    assert resposta.status_code == 200
    assert resposta.get_json()['url_etiqueta'] == 'https://superfrete.test/label.pdf'
    assert mock_get.call_args_list[0].args[0] == 'https://viacep.com.br/ws/50000000/json/'
    assert mock_post.call_args_list[0].kwargs['json']['services'] == '1,2'
    assert mock_post.call_args_list[1].kwargs['json']['service'] == 1
    assert mock_post.call_args_list[2].kwargs['json'] == {'orders': ['sf-order-123']}
    assert all(call.kwargs['headers']['Authorization'] == 'Bearer token-superfrete-teste' for call in mock_post.call_args_list)
    with app.app_context():
        pedido = db.session.get(Pedido, pedido_id)
        assert pedido.superfrete_order_id == 'sf-order-123'
        assert pedido.superfrete_tracking == 'BR123456789'


def test_superfrete_rejeita_endereco_sem_cep_com_erro_400():
    app, _, _ = _criar_app_e_usuario()
    app.config['SUPERFRETE_TOKEN'] = 'token-superfrete-teste'
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.status = 'SEPARACAO'
        pedido.endereco = 'Rua sem CEP, Centro, Recife/PE'
        pedido_id = pedido.id
        db.session.commit()

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        with patch('app.routes.requests.get') as mock_get:
            resposta = client.post(f'/api/admin/gerar-etiqueta/{pedido_id}')

    assert resposta.status_code == 400
    assert resposta.is_json
    assert 'CEP válido' in resposta.get_json()['mensagem']
    mock_get.assert_not_called()


def test_superfrete_reimprime_etiqueta_sem_comprar_novamente():
    app, _, _ = _criar_app_e_usuario()
    app.config['SUPERFRETE_TOKEN'] = 'token-superfrete-teste'
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.status = 'ENVIADO'
        pedido.superfrete_order_id = 'sf-order-existing'
        pedido_id = pedido.id
        db.session.commit()

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        with patch('app.routes.requests.get') as mock_get, patch('app.routes.requests.post') as mock_post:
            mock_get.return_value.ok = True
            mock_get.return_value.json.return_value = {'id': 'sf-order-existing', 'status': 'released'}
            mock_post.return_value.ok = True
            mock_post.return_value.status_code = 200
            mock_post.return_value.json.return_value = {'url': 'https://superfrete.test/reprint.pdf'}
            resposta = client.post(f'/api/admin/gerar-etiqueta/{pedido_id}')

    assert resposta.status_code == 200
    assert resposta.get_json()['reimpressao'] is True
    assert resposta.get_json()['url_etiqueta'] == 'https://superfrete.test/reprint.pdf'
    mock_post.assert_called_once_with(
        'https://api.superfrete.com/api/v0/tag/print',
        json={'orders': ['sf-order-existing']},
        headers=mock_post.call_args.kwargs['headers'],
        timeout=15,
    )


def test_superfrete_reaproveita_envio_pendente_ao_tentar_novamente():
    app, _, _ = _criar_app_e_usuario()
    app.config['SUPERFRETE_TOKEN'] = 'token-superfrete-teste'
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.status = 'SEPARACAO'
        pedido.superfrete_order_id = 'sf-order-pending'
        pedido_id = pedido.id
        db.session.commit()

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        with patch('app.routes.requests.get') as mock_get, patch('app.routes.requests.post') as mock_post:
            mock_get.return_value.ok = True
            mock_get.return_value.json.return_value = {'id': 'sf-order-pending', 'status': 'pending'}
            mock_post.return_value.ok = True
            mock_post.return_value.status_code = 200
            mock_post.return_value.json.return_value = {
                'success': True,
                'purchase': {'orders': [
                    {'id': 'sf-order-pending', 'print': {'url': 'https://superfrete.test/pending.pdf'}},
                ]},
            }
            resposta = client.post(f'/api/admin/gerar-etiqueta/{pedido_id}')

    assert resposta.status_code == 200
    assert resposta.get_json()['url_etiqueta'] == 'https://superfrete.test/pending.pdf'
    mock_post.assert_called_once_with(
        'https://api.superfrete.com/api/v0/checkout',
        json={'orders': ['sf-order-pending']},
        headers=mock_post.call_args.kwargs['headers'],
        timeout=20,
    )


def test_admin_nao_cancela_pedido_enviado():
    app, _, _ = _criar_app_e_usuario()
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.status = 'ENVIADO'
        pedido_id = pedido.id
        produto = Produto.query.one()
        produto.variantes = json.dumps([{'cor': 'Preto', 'tamanhos': [
            {'nome': 'P', 'estoque': 6, 'preco': 100.0},
        ]}])
        produto_id = produto.id
        db.session.commit()

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        resposta = client.post('/api/admin/pedidos/cancelar', json={'id': pedido_id})

    assert resposta.status_code == 409
    with app.app_context():
        assert db.session.get(Pedido, pedido_id).status == 'ENVIADO'
        assert json.loads(db.session.get(Produto, produto_id).variantes)[0]['tamanhos'][0]['estoque'] == 6


def test_admin_exclui_pedido_concluido_sem_devolver_estoque():
    app, _, _ = _criar_app_e_usuario()
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.status = 'CONCLUIDO'
        produto = Produto.query.one()
        produto.variantes = json.dumps([{'cor': 'Preto', 'tamanhos': [
            {'nome': 'P', 'estoque': 6, 'preco': 100.0},
        ]}])
        pedido_id = pedido.id
        db.session.commit()

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        pagina_admin = client.get('/admin').get_data(as_text=True)
        resposta = client.post('/api/admin/pedidos/excluir', json={'id': pedido_id})

    assert resposta.status_code == 200
    assert resposta.get_json()['sucesso'] is True
    assert 'detalhe-excluir' in pagina_admin
    with app.app_context():
        assert db.session.get(Pedido, pedido_id) is None
        assert json.loads(Produto.query.one().variantes)[0]['tamanhos'][0]['estoque'] == 6


def test_admin_nao_confirma_pedido_abaixo_do_minimo():
    app, _, _ = _criar_app_e_usuario()
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.itens = json.dumps([{**json.loads(pedido.itens)[0], 'quantidade': 3}])
        pedido.valor_total = 300
        pedido_id = pedido.id
        db.session.commit()

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        resposta = client.post('/api/admin/pedidos/atualizar-status', json={
            'id': pedido_id,
            'status': 'PAGO',
        })

    assert resposta.status_code == 409
    assert 'mínimo' in resposta.get_json()['mensagem']
    with app.app_context():
        assert db.session.get(Pedido, pedido_id).status == 'ABERTO'


def test_admin_nao_edita_pedido_confirmado_abaixo_do_minimo():
    app, _, _ = _criar_app_e_usuario()
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.status = 'PAGO'
        produto = Produto.query.one()
        produto.variantes = json.dumps([{'cor': 'Preto', 'tamanhos': [
            {'nome': 'P', 'estoque': 6, 'preco': 100.0},
        ]}])
        pedido_id = pedido.id
        db.session.commit()

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        resposta = client.post('/api/admin/pedidos/editar', json={
            'id': pedido_id,
            'quantidades': [3],
        })

    assert resposta.status_code == 409
    assert 'mínimo' in resposta.get_json()['mensagem']
    with app.app_context():
        assert json.loads(db.session.get(Pedido, pedido_id).itens)[0]['quantidade'] == 4
        assert json.loads(Produto.query.one().variantes)[0]['tamanhos'][0]['estoque'] == 6


def test_admin_adiciona_item_ao_pedido_e_reserva_estoque():
    app, _, _ = _criar_app_e_usuario()
    with app.app_context():
        pedido = Pedido.query.one()
        produto = Produto.query.one()
        produto.variantes = json.dumps([{'cor': 'Preto', 'tamanhos': [
            {'nome': 'P', 'estoque': 6, 'preco': 100.0},
            {'nome': 'M', 'estoque': 3, 'preco': 50.0},
        ]}])
        pedido_id = pedido.id
        produto_id = produto.id
        db.session.commit()

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        resposta = client.post('/api/admin/pedidos/editar', json={
            'id': pedido_id,
            'itens': [
                {'id': produto_id, 'cor': 'Preto', 'tamanho': 'P', 'quantidade': 4},
                {'id': produto_id, 'cor': 'Preto', 'tamanho': 'M', 'quantidade': 2},
            ],
        })

    assert resposta.status_code == 200
    assert resposta.get_json()['total'] == 501
    with app.app_context():
        pedido = db.session.get(Pedido, pedido_id)
        tamanhos = json.loads(db.session.get(Produto, produto_id).variantes)[0]['tamanhos']
        assert [(item['tamanho'], item['quantidade']) for item in json.loads(pedido.itens)] == [('P', 4), ('M', 2)]
        assert [tamanho['estoque'] for tamanho in tamanhos] == [6, 1]


def test_admin_remove_item_e_reduz_quantidade_devolve_estoque():
    app, _, _ = _criar_app_e_usuario()
    with app.app_context():
        pedido = Pedido.query.one()
        produto = Produto.query.one()
        produto.variantes = json.dumps([{'cor': 'Preto', 'tamanhos': [
            {'nome': 'P', 'estoque': 6, 'preco': 100.0},
            {'nome': 'M', 'estoque': 3, 'preco': 50.0},
        ]}])
        pedido.itens = json.dumps([
            {'id': produto.id, 'nome': produto.nome, 'cor': 'Preto', 'tamanho': 'P', 'preco': 100.0, 'quantidade': 4},
            {'id': produto.id, 'nome': produto.nome, 'cor': 'Preto', 'tamanho': 'M', 'preco': 50.0, 'quantidade': 2},
        ])
        pedido.valor_total = 500
        pedido_id = pedido.id
        produto_id = produto.id
        db.session.commit()

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        resposta = client.post('/api/admin/pedidos/editar', json={
            'id': pedido_id,
            'itens': [{'id': produto_id, 'cor': 'Preto', 'tamanho': 'P', 'quantidade': 2}],
        })

    assert resposta.status_code == 200
    assert resposta.get_json()['total'] == 200
    with app.app_context():
        pedido = db.session.get(Pedido, pedido_id)
        tamanhos = json.loads(db.session.get(Produto, produto_id).variantes)[0]['tamanhos']
        assert [(item['tamanho'], item['quantidade']) for item in json.loads(pedido.itens)] == [('P', 2)]
        assert [tamanho['estoque'] for tamanho in tamanhos] == [8, 5]


def test_admin_rejeita_adicao_sem_estoque_sem_alterar_pedido_ou_estoque():
    app, _, _ = _criar_app_e_usuario()
    with app.app_context():
        pedido = Pedido.query.one()
        produto = Produto.query.one()
        produto.variantes = json.dumps([{'cor': 'Preto', 'tamanhos': [
            {'nome': 'P', 'estoque': 6, 'preco': 100.0},
            {'nome': 'M', 'estoque': 3, 'preco': 50.0},
        ]}])
        pedido_id = pedido.id
        produto_id = produto.id
        itens_antes = pedido.itens
        db.session.commit()

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        resposta = client.post('/api/admin/pedidos/editar', json={
            'id': pedido_id,
            'itens': [
                {'id': produto_id, 'cor': 'Preto', 'tamanho': 'P', 'quantidade': 4},
                {'id': produto_id, 'cor': 'Preto', 'tamanho': 'M', 'quantidade': 4},
            ],
        })

    assert resposta.status_code == 409
    assert 'Estoque insuficiente' in resposta.get_json()['mensagem']
    with app.app_context():
        assert db.session.get(Pedido, pedido_id).itens == itens_antes
        tamanhos = json.loads(db.session.get(Produto, produto_id).variantes)[0]['tamanhos']
        assert [tamanho['estoque'] for tamanho in tamanhos] == [6, 3]


def test_admin_recupera_pedido_cancelado_com_estoque_e_coloca_em_pagamento():
    app, _, _ = _criar_app_e_usuario()
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.status = 'CANCELADO'
        pedido_id = pedido.id
        produto = Produto.query.one()
        produto_id = produto.id
        db.session.commit()

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        resposta = client.post(f'/admin/pedido/{pedido_id}/recuperar')

    assert resposta.status_code == 200
    assert resposta.get_json() == {
        'success': True,
        'warnings': [],
        'itens_recuperados': 1,
    }
    with app.app_context():
        pedido = db.session.get(Pedido, pedido_id)
        produto = db.session.get(Produto, produto_id)
        tamanho = json.loads(produto.variantes)[0]['tamanhos'][0]
        movimento = EstoqueMovimento.query.filter_by(
            pedido_id=pedido_id,
            origem='AJUSTE_ADMIN',
            motivo='Recuperação de pedido pago após cancelamento',
        ).one()
        assert pedido.status == 'PAGAMENTO'
        assert pedido.data_pagamento is None
        assert tamanho['estoque'] == 6
        assert movimento.tipo == 'SAIDA'
        assert movimento.qtde_alterada == -4

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        resposta_repetida = client.post(f'/admin/pedido/{pedido_id}/recuperar')

    assert resposta_repetida.status_code == 409
    with app.app_context():
        tamanho = json.loads(db.session.get(Produto, produto_id).variantes)[0]['tamanhos'][0]
        assert tamanho['estoque'] == 6
        assert EstoqueMovimento.query.filter_by(pedido_id=pedido_id).count() == 1


def test_admin_nao_recupera_pedido_cancelado_sem_estoque_suficiente():
    app, _, _ = _criar_app_e_usuario()
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.status = 'CANCELADO'
        pedido_id = pedido.id
        produto = Produto.query.one()
        produto.variantes = json.dumps([{
            'cor': 'Preto',
            'tamanhos': [{'nome': 'P', 'estoque': 2, 'preco': 100.0}],
        }])
        produto_id = produto.id
        db.session.commit()

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        resposta = client.post(f'/admin/pedido/{pedido_id}/recuperar')

    assert resposta.status_code == 409
    assert resposta.get_json() == {
        'success': False,
        'error': 'estoque_insuficiente',
        'message': (
            'A recuperação foi bloqueada. Substitua as peças indisponíveis antes de tentar novamente. '
            'Estoque insuficiente para Produto teste (Preto, P). '
            'Solicitado: 4; disponível: 2.'
        ),
        'itens_indisponiveis': [
            'Estoque insuficiente para Produto teste (Preto, P). '
            'Solicitado: 4; disponível: 2.'
        ],
        'pedido_id': pedido_id,
    }
    with app.app_context():
        pedido = db.session.get(Pedido, pedido_id)
        produto = db.session.get(Produto, produto_id)
        assert pedido.status == 'CANCELADO'
        assert json.loads(produto.variantes)[0]['tamanhos'][0]['estoque'] == 2
        assert EstoqueMovimento.query.filter_by(pedido_id=pedido_id).count() == 0


def test_admin_bloqueia_recuperacao_quando_alguma_variacao_esgotou():
    app, _, _ = _criar_app_e_usuario()
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.status = 'CANCELADO'
        pedido.itens = json.dumps([
            {'id': 1, 'nome': 'Produto teste', 'cor': 'Preto', 'tamanho': 'P', 'preco': 100, 'quantidade': 4},
            {'id': 1, 'nome': 'Produto teste', 'cor': 'Preto', 'tamanho': 'M', 'preco': 100, 'quantidade': 2},
        ])
        pedido_id = pedido.id
        produto = Produto.query.one()
        produto.variantes = json.dumps([{
            'cor': 'Preto',
            'tamanhos': [
                {'nome': 'P', 'estoque': 10, 'preco': 100},
                {'nome': 'M', 'estoque': 1, 'preco': 100},
            ],
        }])
        produto_id = produto.id
        db.session.commit()

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        resposta = client.post(f'/admin/pedido/{pedido_id}/recuperar')

    assert resposta.status_code == 409
    dados = resposta.get_json()
    assert dados['success'] is False
    assert dados['error'] == 'estoque_insuficiente'
    assert 'Substitua as peças indisponíveis' in dados['message']
    assert 'Solicitado: 2; disponível: 1.' in dados['itens_indisponiveis'][0]
    with app.app_context():
        pedido = db.session.get(Pedido, pedido_id)
        produto = db.session.get(Produto, produto_id)
        itens = json.loads(pedido.itens)
        tamanhos = json.loads(produto.variantes)[0]['tamanhos']
        assert pedido.status == 'CANCELADO'
        assert [item['tamanho'] for item in itens] == ['P', 'M']
        assert pedido.valor_total == 400
        assert [tamanho['estoque'] for tamanho in tamanhos] == [10, 1]


def test_admin_recupera_pedido_abandonado_para_aguardando_pagamento():
    app, _, _ = _criar_app_e_usuario()
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.status = 'ABANDONADO'
        pedido.forma_pagamento = 'MERCADO_PAGO'
        pedido_id = pedido.id
        db.session.commit()

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        resposta = client.post(f'/admin/pedido/{pedido_id}/recuperar')

    assert resposta.status_code == 200
    assert resposta.get_json()['success'] is True
    with app.app_context():
        pedido = db.session.get(Pedido, pedido_id)
        assert pedido.status == 'PAGAMENTO'
        assert pedido.data_pagamento is None


def test_admin_recupera_pedido_expirado_e_limpa_pix_inativo():
    app, _, _ = _criar_app_e_usuario()
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.status = 'EXPIRADO'
        pedido.forma_pagamento = 'MERCADO_PAGO'
        pedido.payment_id = 'pix-antigo'
        pedido.pix_ativo = False
        pedido.pix_expira_em = datetime.utcnow()
        pedido.pix_expirado_em = datetime.utcnow()
        pedido_id = pedido.id
        db.session.commit()

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        resposta = client.post(f'/admin/pedido/{pedido_id}/recuperar')

    assert resposta.status_code == 200
    with app.app_context():
        pedido = db.session.get(Pedido, pedido_id)
        assert pedido.status == 'PAGAMENTO'
        assert pedido.payment_id is None
        assert pedido.pix_ativo is False
        assert pedido.pix_expira_em is None
        assert pedido.pix_expirado_em is None


def test_admin_emite_pedido_com_nome_cliente_total_excursao_e_estoque():
    app, _, _ = _criar_app_e_usuario()
    with app.app_context():
        produto = Produto.query.one()
        produto_id = produto.id

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        assert client.get('/api/admin/pedidos').status_code == 200
        assert client.get('/api/admin/dashboard').status_code == 200
        resposta = client.post('/api/admin/pedidos/criar', json={
            'nome_cliente': 'Cliente Emitido',
            'whatsapp': '(81) 98888-7777',
            'endereco': 'Rua Nova, 10',
            'observacao': 'Separar com cuidado',
            'frete_tipo': 'Excursão',
            'status_pagamento': 'PAGO',
            'itens': [{
                'id': produto_id,
                'cor': 'Preto',
                'tamanho': 'P',
                'quantidade': 4,
            }],
        })

    assert resposta.status_code == 201
    dados = resposta.get_json()
    assert dados['sucesso'] is True
    assert dados['status'] == 'PAGO'
    assert dados['total'] == 404
    assert dados['total_pedido'] == 414
    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        pedidos = client.get('/api/admin/pedidos').get_json()
        dashboard = client.get('/api/admin/dashboard').get_json()
    assert any(pedido['id'] == dados['pedido_id'] for pedido in pedidos)
    assert dashboard['kpis']['faturamento'] == 414
    with app.app_context():
        pedido = db.session.get(Pedido, dados['pedido_id'])
        produto = db.session.get(Produto, produto_id)
        assert pedido.nome_cliente == 'Cliente Emitido'
        assert pedido.usuario.whatsapp == '81988887777'
        assert pedido.status == 'PAGO'
        assert pedido.frete_tipo == 'Excursão'
        assert pedido.frete_estimado == 10
        assert pedido.valor_total == 404
        assert pedido.data_pagamento is not None
        assert pedido.numero_separacao == 1
        assert json.loads(produto.variantes)[0]['tamanhos'][0]['estoque'] == 6


def test_admin_edita_itens_de_pedido_cancelado_sem_alterar_estoque():
    app, _, _ = _criar_app_e_usuario()
    with app.app_context():
        pedido = Pedido.query.one()
        pedido.status = 'CANCELADO'
        pedido_id = pedido.id
        produto = Produto.query.one()
        produto.variantes = json.dumps([{
            'cor': 'Preto',
            'tamanhos': [{'nome': 'P', 'estoque': 2, 'preco': 100.0}],
        }])
        produto_id = produto.id
        db.session.commit()

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        resposta = client.post('/api/admin/pedidos/editar', json={
            'id': pedido_id,
            'itens': [{'id': produto_id, 'cor': 'Preto', 'tamanho': 'P', 'quantidade': 2}],
        })

    assert resposta.status_code == 200
    with app.app_context():
        pedido = db.session.get(Pedido, pedido_id)
        produto = db.session.get(Produto, produto_id)
        assert pedido.status == 'CANCELADO'
        assert json.loads(pedido.itens)[0]['quantidade'] == 2
        assert json.loads(produto.variantes)[0]['tamanhos'][0]['estoque'] == 2
        assert EstoqueMovimento.query.filter_by(pedido_id=pedido_id).count() == 0


def test_checkout_nao_consulta_cep_nem_exige_endereco():
    app, nome, whatsapp = _criar_app_e_usuario()
    app.config['MERCADO_PAGO_ACCESS_TOKEN'] = 'TEST-TOKEN'
    with app.app_context():
        Pedido.query.delete()
        produto = Produto.query.one()
        produto.variantes = json.dumps([{'cor': 'Preto', 'tamanhos': [
            {'nome': 'P', 'estoque': 10, 'preco': 100},
        ]}])
        produto_id = produto.id
        nome_produto = produto.nome
        db.session.commit()

    with app.test_client() as client:
        login = client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        assert login.get_json()['sucesso'] is True

        with patch('app.routes.requests.get') as mock_get:
            resposta_cep = client.post('/consultar-cep', json={'cep': 'inválido'})
            assert resposta_cep.status_code == 404
            mock_get.assert_not_called()

        sincronizacao = client.post('/api/carrinho/sync', json={'carrinho': [{
            'id': produto_id,
            'nome': nome_produto,
            'cor': 'Preto',
            'tamanho': 'P',
            'quantidade': 4,
        }]})
        assert sincronizacao.get_json()['sucesso'] is True

        with patch('app.routes.mercadopago.SDK') as mock_sdk:
            criar_pagamento = _mock_criacao_pagamento_pix(mock_sdk)
            resposta_checkout = client.post('/checkout-mercadopago', json={})

    dados_checkout = resposta_checkout.get_json()
    assert dados_checkout['sucesso'] is True
    assert dados_checkout['qr_code'] == 'pix-copia-e-cola'
    assert criar_pagamento.call_args.args[0]['external_reference'] == '1'
    with app.app_context():
        pedido = Pedido.query.one()
        assert pedido.status == 'PAGAMENTO'
        assert pedido.endereco is None


def test_cadastro_login_nome_whatsapp_e_carrossel_principal():
    app, _, _ = _criar_app_e_usuario()

    with app.test_client() as client:
        cadastro = client.post('/api/cadastro', json={
            'nome': '  Maria da Silva  ',
            'whatsapp': '+55 (81) 98888-7777',
        })
        assert cadastro.get_json()['sucesso'] is True

        with client.session_transaction() as sessao:
            sessao.clear()

        login = client.post('/api/login', json={
            'nome': 'maria da silva',
            'whatsapp': '5581988887777',
        })
        assert login.get_json()['sucesso'] is True

        pagina = client.get('/').get_data(as_text=True)
        assert pagina.count('class="hero-slide"') + pagina.count('class="hero-slide is-active"') == 3
        assert 'id="loginNome"' in pagina
        assert 'id="loginWhatsapp"' in pagina
        assert 'id="loginEmail"' not in pagina
        assert 'id="cadEmail"' not in pagina


def test_busca_catalogo_encontra_produto_fora_das_promocoes():
    app, _, _ = _criar_app_e_usuario()

    with app.test_client() as client:
        resposta = client.get('/api/produtos/buscar?q=REF-TESTE')

    assert resposta.status_code == 200
    produtos = resposta.get_json()
    assert len(produtos) == 1
    assert produtos[0]['codigo'] == 'REF-TESTE'
    assert produtos[0]['nome'] == 'Produto teste'


def test_admin_conclui_pedidos_em_lote_e_retorna_pedidos_nao_elegiveis():
    app, _, _ = _criar_app_e_usuario()
    with app.app_context():
        pedido_pago = Pedido.query.one()
        pedido_pago.status = 'PAGO'
        pedido_enviado = Pedido(
            usuario_id=pedido_pago.usuario_id,
            status='ENVIADO',
            itens=pedido_pago.itens,
            valor_total=pedido_pago.valor_total,
        )
        pedido_aberto = Pedido(
            usuario_id=pedido_pago.usuario_id,
            status='ABERTO',
            itens=pedido_pago.itens,
            valor_total=pedido_pago.valor_total,
        )
        db.session.add_all([pedido_enviado, pedido_aberto])
        db.session.commit()
        ids = [pedido_pago.id, pedido_enviado.id, pedido_aberto.id]

    with app.test_client() as client:
        with client.session_transaction() as sessao:
            sessao['admin_logado'] = True
        resposta = client.post('/api/admin/pedidos/concluir-em-lote', json={'ids': ids})

    assert resposta.status_code == 200
    dados = resposta.get_json()
    assert dados['sucesso'] is True
    assert set(dados['atualizados']) == set(ids[:2])
    assert dados['falhas'] == [{
        'id': ids[2],
        'mensagem': 'Só é possível concluir pedidos após a confirmação do pagamento.',
    }]
    with app.app_context():
        assert [db.session.get(Pedido, pedido_id).status for pedido_id in ids] == [
            'CONCLUIDO',
            'CONCLUIDO',
            'ABERTO',
        ]
