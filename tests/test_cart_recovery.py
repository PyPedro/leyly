import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from app import create_app, db
from app.models import Admin, CarrinhoVisitante, Pedido, Produto, Usuario
from app.routes import enviar_notificacao_carrinho, limpar_carrinhos_abandonados, utc_para_recife


@pytest.fixture
def recovery_app(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABASE_URL', f"sqlite:///{(tmp_path / 'cart-recovery.sqlite').as_posix()}")
    monkeypatch.delenv('UPLOAD_DIR', raising=False)
    app = create_app()
    app.config['TESTING'] = True
    with app.app_context():
        db.drop_all()
        db.create_all()
        admin = Admin(
            email='vendedora-recuperacao@leyly.com',
            senha='hash',
            tipo_acesso='vendedora',
        )
        usuario = Usuario(
            nome='Cliente Recuperação',
            email='cliente-recuperacao@leyly.com',
            senha='hash',
            whatsapp='81999999999',
        )
        produto = Produto(
            codigo='REF-32',
            nome='Produto de recuperação',
            preco=32,
            etiqueta='TESTE',
            imagem_url='img/teste.jpg',
            ativo=True,
            variantes=json.dumps([{
                'cor': 'Preto',
                'tamanhos': [
                    {'nome': 'P', 'estoque': 10, 'preco': 32},
                    {'nome': 'M', 'estoque': 10, 'preco': 32},
                ],
            }]),
        )
        db.session.add_all([admin, usuario, produto])
        db.session.commit()
        ids = (admin.id, usuario.id, produto.id)
    yield app, ids
    with app.app_context():
        db.session.remove()
        db.drop_all()


def _login_vendedora(client, admin_id):
    with client.session_transaction() as sessao:
        sessao['admin_logado'] = True
        sessao['admin_id'] = admin_id


def _novo_pedido(usuario_id, produto_id, minutos, status='ABERTO'):
    agora = datetime.utcnow()
    return Pedido(
        usuario_id=usuario_id,
        criado_em=agora - timedelta(minutes=minutos),
        ultima_atividade_cliente_em=agora - timedelta(minutes=minutos),
        data_atualizacao=agora,
        status=status,
        itens=json.dumps([{
            'id': produto_id,
            'nome': 'Produto de recuperação',
            'referencia': 'REF-32',
            'tamanho': 'P',
            'cor': 'Preto',
            'preco': 32.32,
            'quantidade': 1,
        }]),
        valor_total=32.32,
    )


def test_busca_admin_limita_a_dez_e_retorna_preco_com_acrescimo(recovery_app):
    app, (admin_id, _, produto_id) = recovery_app
    with app.app_context():
        for numero in range(10):
            db.session.add(Produto(
                codigo=f'REF-OUTRO-{numero}',
                nome=f'Produto adicional {numero}',
                preco=32,
                etiqueta='TESTE',
                imagem_url='img/teste.jpg',
                ativo=True,
                variantes=json.dumps([{
                    'cor': 'Azul',
                    'tamanhos': [{'nome': 'P', 'estoque': 1, 'preco': 32}],
                }]),
            ))
        db.session.commit()

    with app.test_client() as client:
        _login_vendedora(client, admin_id)
        resposta = client.get('/admin/api/buscar-produtos?q=Produto')
        resposta_referencia = client.get('/admin/api/buscar-produtos?q=REF-32')

    assert resposta.status_code == 200
    produtos = resposta.get_json()
    assert len(produtos) == 10
    assert resposta_referencia.status_code == 200
    produto_encontrado = resposta_referencia.get_json()[0]
    assert produto_encontrado['id'] == produto_id
    assert produto_encontrado['variantes'][0]['tamanhos'][0]['preco'] == 32.32


def test_edicao_de_pedido_grava_o_preco_com_acrescimo_em_itens_adicionados(recovery_app):
    app, (admin_id, usuario_id, produto_id) = recovery_app
    with app.app_context():
        pedido = _novo_pedido(usuario_id, produto_id, 5)
        db.session.add(pedido)
        db.session.commit()
        pedido_id = pedido.id

    with app.test_client() as client:
        _login_vendedora(client, admin_id)
        resposta = client.post('/api/admin/pedidos/editar', json={
            'id': pedido_id,
            'nome_cliente': 'Cliente Recuperação',
            'itens': [
                {'id': produto_id, 'cor': 'Preto', 'tamanho': 'P', 'quantidade': 1},
                {'id': produto_id, 'cor': 'Preto', 'tamanho': 'M', 'quantidade': 1},
            ],
        })

    assert resposta.status_code == 200
    with app.app_context():
        pedido_salvo = db.session.get(Pedido, pedido_id)
        itens = json.loads(pedido_salvo.itens)
        assert {item['tamanho']: item['preco'] for item in itens} == {'P': 32.32, 'M': 32.32}
        assert all(item['referencia'] == 'REF-32' for item in itens)


@pytest.mark.parametrize('status', ['CANCELADO', 'EXPIRADO', 'ABANDONADO'])
def test_pedidos_recuperaveis_podem_substituir_itens_sem_alterar_estoque(recovery_app, status):
    app, (admin_id, usuario_id, produto_id) = recovery_app
    with app.app_context():
        pedido = _novo_pedido(usuario_id, produto_id, 5, status=status)
        db.session.add(pedido)
        db.session.commit()
        pedido_id = pedido.id

    with app.test_client() as client:
        _login_vendedora(client, admin_id)
        resposta = client.post('/api/admin/pedidos/editar', json={
            'id': pedido_id,
            'itens': [
                {'id': produto_id, 'cor': 'Preto', 'tamanho': 'M', 'quantidade': 1},
            ],
        })

    assert resposta.status_code == 200
    with app.app_context():
        pedido_salvo = db.session.get(Pedido, pedido_id)
        assert json.loads(pedido_salvo.itens)[0]['tamanho'] == 'M'
        produto = db.session.get(Produto, produto_id)
        tamanhos = json.loads(produto.variantes)[0]['tamanhos']
        assert [tamanho['estoque'] for tamanho in tamanhos] == [10, 10]


def test_confirmacao_fora_do_site_converte_carrinho_visitante_em_pedido(recovery_app):
    app, (admin_id, _, produto_id) = recovery_app
    item = {
        'id': produto_id,
        'nome': 'Produto de recuperação',
        'referencia': 'REF-32',
        'tamanho': 'P',
        'cor': 'Preto',
        'preco': 32.32,
        'quantidade': 10,
    }
    with app.app_context():
        carrinho = CarrinhoVisitante(
            session_token_hash='hash-confirmacao-carrinho-grande',
            nome_cliente='Gleicielle Reis',
            whatsapp='81999999999',
            status='ABERTO',
            itens=json.dumps([item]),
            valor_total=323.20,
            frete_tipo='Não selecionado',
            frete_estimado=0,
        )
        db.session.add(carrinho)
        usuario = Usuario.query.first()
        usuario.pedido_sem_minimo = True
        db.session.commit()
        carrinho_id = carrinho.id

    with app.test_client() as client:
        _login_vendedora(client, admin_id)
        resposta = client.post('/api/admin/pedidos/confirmar-pagamento', json={
            'id': f'visitante-{carrinho_id}',
            'forma_pagamento': 'FORA_DO_SITE',
        })
        repetida = client.post('/api/admin/pedidos/confirmar-pagamento', json={
            'id': f'visitante-{carrinho_id}',
            'forma_pagamento': 'FORA_DO_SITE',
        })

    assert resposta.status_code == 200
    assert resposta.get_json()['pedido_id'] > 0
    assert repetida.status_code == 200
    assert repetida.get_json()['ja_confirmado'] is True
    with app.app_context():
        carrinho_salvo = db.session.get(CarrinhoVisitante, carrinho_id)
        pedido = db.session.get(Pedido, carrinho_salvo.pedido_id)
        assert carrinho_salvo.status == 'CONVERTIDO'
        assert pedido.status == 'PAGO'
        assert pedido.forma_pagamento == 'FORA_DO_SITE'
        assert len(json.loads(pedido.itens)) == 1
        produto = db.session.get(Produto, produto_id)
        assert json.loads(produto.variantes)[0]['tamanhos'][0]['estoque'] == 0


def test_confirmacao_visitante_informa_campo_obrigatorio_faltante(recovery_app):
    app, (admin_id, _, produto_id) = recovery_app
    item = {
        'id': produto_id,
        'nome': 'Produto de recuperação',
        'tamanho': 'P',
        'cor': 'Preto',
        'preco': 32.32,
        'quantidade': 1,
    }
    with app.app_context():
        carrinho = CarrinhoVisitante(
            session_token_hash='hash-confirmacao-sem-dados',
            nome_cliente='',
            whatsapp='',
            status='ABERTO',
            itens=json.dumps([item]),
            valor_total=32.32,
        )
        db.session.add(carrinho)
        db.session.commit()
        carrinho_id = carrinho.id

    with app.test_client() as client:
        _login_vendedora(client, admin_id)
        resposta = client.post('/api/admin/pedidos/confirmar-pagamento', json={
            'id': f'visitante-{carrinho_id}',
            'forma_pagamento': 'FORA_DO_SITE',
        })

    assert resposta.status_code == 400
    assert 'nome do cliente' in resposta.get_json()['mensagem'].lower()


def test_recuperacao_aplica_substituicao_da_tela_antes_de_reservar(recovery_app):
    app, (admin_id, usuario_id, produto_id) = recovery_app
    with app.app_context():
        pedido = _novo_pedido(usuario_id, produto_id, 5, status='CANCELADO')
        db.session.add(pedido)
        db.session.commit()
        pedido_id = pedido.id
        produto = db.session.get(Produto, produto_id)
        variantes = json.loads(produto.variantes)
        variantes[0]['tamanhos'][0]['estoque'] = 0
        variantes[0]['tamanhos'][1]['estoque'] = 3
        produto.variantes = json.dumps(variantes)
        db.session.commit()

    with app.test_client() as client:
        _login_vendedora(client, admin_id)
        resposta = client.post(f'/admin/pedido/{pedido_id}/recuperar', json={
            'itens': [
                {'id': produto_id, 'cor': 'Preto', 'tamanho': 'M', 'quantidade': 1},
            ],
        })

    assert resposta.status_code == 200
    dados = resposta.get_json()
    assert dados['status'] == 'PAGAMENTO'
    assert dados['itens'][0]['tamanho'] == 'M'
    with app.app_context():
        pedido_salvo = db.session.get(Pedido, pedido_id)
        assert pedido_salvo.status == 'PAGAMENTO'
        assert json.loads(pedido_salvo.itens)[0]['tamanho'] == 'M'
        produto_salvo = db.session.get(Produto, produto_id)
        tamanhos = json.loads(produto_salvo.variantes)[0]['tamanhos']
        assert tamanhos[0]['estoque'] == 0
        assert tamanhos[1]['estoque'] == 2

def test_sync_do_carrinho_ignora_preco_do_navegador_e_grava_preco_final(recovery_app):
    app, (_, usuario_id, produto_id) = recovery_app
    with app.app_context():
        usuario = db.session.get(Usuario, usuario_id)
        nome = usuario.nome
        whatsapp = usuario.whatsapp

    with app.test_client() as client:
        login = client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        resposta = client.post('/api/carrinho/sync', json={
            'frete_tipo': 'Retirada em Surubim',
            'carrinho': [{
                'id': produto_id,
                'nome': 'Produto de recuperação',
                'tamanho': 'P',
                'cor': 'Preto',
                'preco': 1,
                'quantidade': 1,
            }],
        })

    assert login.get_json()['sucesso'] is True
    assert resposta.status_code == 200
    assert resposta.get_json()['carrinho'][0]['preco'] == 32.32
    with app.app_context():
        pedido = Pedido.query.one()
        assert json.loads(pedido.itens)[0]['preco'] == 32.32
        assert pedido.valor_total == 32.32


def test_sync_substitui_quantidade_e_deduplica_variacoes(recovery_app):
    app, (_, usuario_id, produto_id) = recovery_app
    with app.app_context():
        usuario = db.session.get(Usuario, usuario_id)
        nome = usuario.nome
        whatsapp = usuario.whatsapp

    itens_com_duplicata = [
        {'id': produto_id, 'cor': 'Preto', 'tamanho': 'P', 'quantidade': 2},
        {'id': produto_id, 'cor': 'preto', 'tamanho': 'p', 'quantidade': 3},
    ]
    with app.test_client() as client:
        client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        primeira_sync = client.post('/api/carrinho/sync', json={
            'frete_tipo': 'Retirada em Surubim',
            'carrinho': itens_com_duplicata,
        })
        segunda_sync = client.post('/api/carrinho/sync', json={
            'frete_tipo': 'Retirada em Surubim',
            'carrinho': itens_com_duplicata,
        })

    assert primeira_sync.status_code == 200
    assert segunda_sync.status_code == 200
    with app.app_context():
        pedido = Pedido.query.one()
        itens_salvos = json.loads(pedido.itens)
        assert len(itens_salvos) == 1
        assert itens_salvos[0]['quantidade'] == 3
        assert pedido.valor_total == 96.96
        produto = db.session.get(Produto, produto_id)
        tamanho = json.loads(produto.variantes)[0]['tamanhos'][0]
        assert tamanho['estoque'] == 7


def test_sync_nao_altera_pedido_com_pix_e_abre_pedido_separado(recovery_app):
    app, (_, usuario_id, produto_id) = recovery_app
    with app.app_context():
        usuario = db.session.get(Usuario, usuario_id)
        nome = usuario.nome
        whatsapp = usuario.whatsapp

    item = {
        'id': produto_id,
        'nome': 'Produto de recuperação',
        'tamanho': 'P',
        'cor': 'Preto',
        'quantidade': 1,
    }
    with app.test_client() as client:
        client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        primeira_sync = client.post('/api/carrinho/sync', json={
            'frete_tipo': 'Retirada em Surubim',
            'carrinho': [item],
        })
        assert primeira_sync.status_code == 200
        pedido_id = primeira_sync.get_json()['pedido_id']

        with app.app_context():
            pedido = db.session.get(Pedido, pedido_id)
            pedido.status = 'PAGAMENTO'
            pedido.forma_pagamento = 'MERCADO_PAGO'
            pedido.payment_id = '123456'
            db.session.commit()
            itens_originais = pedido.itens
            valor_original = pedido.valor_total

        sync_vazio = client.post('/api/carrinho/sync', json={'carrinho': []})
        sync_pedido_finalizado = client.post('/api/carrinho/sync', json={
            'pedido_id': pedido_id,
            'carrinho': [item],
        })
        sync_novo_pedido = client.post('/api/carrinho/sync', json={
            'frete_tipo': 'Retirada em Surubim',
            'carrinho': [item],
        })

    assert sync_vazio.status_code == 409
    assert sync_pedido_finalizado.status_code == 409
    assert sync_novo_pedido.status_code == 200
    novo_pedido_id = sync_novo_pedido.get_json()['pedido_id']
    assert novo_pedido_id != pedido_id
    with app.app_context():
        pedido_pix = db.session.get(Pedido, pedido_id)
        novo_pedido = db.session.get(Pedido, novo_pedido_id)
        produto = db.session.get(Produto, produto_id)
        assert pedido_pix.status == 'PAGAMENTO'
        assert pedido_pix.itens == itens_originais
        assert pedido_pix.valor_total == valor_original
        assert novo_pedido.status == 'ABERTO'
        assert json.loads(novo_pedido.itens)[0]['quantidade'] == 1
        tamanho = json.loads(produto.variantes)[0]['tamanhos'][0]
        assert tamanho['estoque'] == 8


def test_sacola_visitante_deduplica_variacoes_sem_somar_quantidades(recovery_app):
    app, (_, _, produto_id) = recovery_app
    with app.test_client() as client:
        resposta = client.post('/api/carrinho/visitante', json={
            'nome': 'Cliente Visitante',
            'whatsapp': '(81) 9 9999-9999',
            'carrinho': [
                {'id': produto_id, 'cor': 'Preto', 'tamanho': 'P', 'quantidade': 2},
                {'id': produto_id, 'cor': 'preto', 'tamanho': 'p', 'quantidade': 3},
            ],
        })

    assert resposta.status_code == 200
    assert len(resposta.get_json()['carrinho']) == 1
    assert resposta.get_json()['carrinho'][0]['quantidade'] == 3
    assert resposta.get_json()['carrinho'][0]['preco'] == 32.32
    with app.app_context():
        carrinho_visitante = CarrinhoVisitante.query.one()
        itens_salvos = json.loads(carrinho_visitante.itens)
        assert len(itens_salvos) == 1
        assert itens_salvos[0]['quantidade'] == 3
        assert carrinho_visitante.valor_total == 96.96


def test_login_com_nome_e_whatsapp_inicia_checkout_sem_cadastro_previo(recovery_app):
    app, (_, usuario_existente_id, produto_id) = recovery_app
    with app.app_context():
        usuario_existente = db.session.get(Usuario, usuario_existente_id)
        whatsapp_existente = usuario_existente.whatsapp

    itens = [{
        'id': produto_id,
        'nome': 'Produto de recuperação',
        'tamanho': 'P',
        'cor': 'Preto',
        'preco': 32.32,
        'quantidade': 2,
    }]
    with app.test_client() as client:
        carrinho_visitante = client.post('/api/carrinho/visitante', json={
            'nome': 'Cliente Visitante',
            'whatsapp': '(81) 9 9999-9999',
            'carrinho': itens,
        })
        login = client.post('/api/login', json={
            'nome': 'Nova Cliente',
            'whatsapp': '81988887777',
        })
        sincronizacao = client.post('/api/carrinho/sync', json={
            'carrinho': carrinho_visitante.get_json()['carrinho'],
            'frete_tipo': 'Retirada em Surubim',
        })

    assert login.status_code == 200
    assert login.get_json() == {'sucesso': True, 'nome': 'Nova Cliente'}
    assert sincronizacao.status_code == 200
    with app.app_context():
        usuario_novo = Usuario.query.filter_by(whatsapp='81988887777').one()
        usuario_existente = db.session.get(Usuario, usuario_existente_id)
        pedido = Pedido.query.filter_by(usuario_id=usuario_novo.id, status='ABERTO').one()
        carrinho_visitante = CarrinhoVisitante.query.one()
        assert usuario_novo.nome == 'Nova Cliente'
        assert usuario_novo.email.endswith('@clientes.leyly.local')
        assert usuario_existente.whatsapp == whatsapp_existente
        assert usuario_existente.nome == 'Cliente Recuperação'
        assert json.loads(pedido.itens)[0]['quantidade'] == 2
        assert carrinho_visitante.status == 'CONVERTIDO'
        assert carrinho_visitante.pedido_id == pedido.id


def test_sacola_visitante_aparece_no_painel_sem_reservar_estoque(recovery_app):
    app, (admin_id, usuario_id, produto_id) = recovery_app
    with app.test_client() as client:
        sincronizacao = client.post('/api/carrinho/visitante', json={
            'nome': 'Cliente Visitante',
            'whatsapp': '(81) 9 9999-9999',
            'carrinho': [{
                'id': produto_id,
                'nome': 'Produto de recuperação',
                'tamanho': 'P',
                'cor': 'Preto',
                'preco': 1,
                'quantidade': 2,
            }],
        })
        abertura = datetime.utcnow() - timedelta(minutes=10)
        atualizacao = abertura + timedelta(minutes=5)
        with app.app_context():
            carrinho_visitante = CarrinhoVisitante.query.one()
            carrinho_visitante.criado_em = abertura
            carrinho_visitante.ultima_atividade_cliente_em = atualizacao
            carrinho_visitante.data_atualizacao = atualizacao
            db.session.add(Pedido(
                usuario_id=usuario_id,
                status='ABERTO',
                itens=json.dumps([{
                    'id': produto_id,
                    'nome': 'Produto de recuperação',
                    'tamanho': 'P',
                    'cor': 'Preto',
                    'preco': 32.32,
                    'quantidade': 1,
                }]),
                criado_em=abertura,
                data_atualizacao=atualizacao,
            ))
            db.session.commit()
        _login_vendedora(client, admin_id)
        pedidos = client.get('/api/admin/pedidos')

    assert sincronizacao.status_code == 200
    assert sincronizacao.get_json()['carrinho'][0]['preco'] == 32.32
    assert pedidos.status_code == 200
    visitantes = [pedido for pedido in pedidos.get_json() if pedido.get('is_guest_cart')]
    assert len(visitantes) == 1
    assert visitantes[0]['cliente'] == 'Cliente Visitante'
    assert visitantes[0]['minutos_inativo'] == 5
    horario_abertura = utc_para_recife(abertura).strftime('%d/%m/%Y %H:%M')
    assert visitantes[0]['aberto_em'] == horario_abertura
    pedido_identificado = next(pedido for pedido in pedidos.get_json() if not pedido.get('is_guest_cart'))
    assert pedido_identificado['aberto_em'] == horario_abertura
    assert visitantes[0]['total'] == 64.64
    assert visitantes[0]['itens'][0]['quantidade'] == 2
    with app.app_context():
        produto = db.session.get(Produto, produto_id)
        assert json.loads(produto.variantes)[0]['tamanhos'][0]['estoque'] == 10
        assert CarrinhoVisitante.query.one().status == 'ABERTO'


def test_sacola_visitante_salva_identificacao_e_exibe_whatsapp_no_painel(recovery_app):
    app, (admin_id, _, produto_id) = recovery_app
    with app.test_client() as client:
        sincronizacao = client.post('/api/carrinho/visitante', json={
            'nome': '  Maria   Cliente ',
            'whatsapp': '(81) 9 9999-9999',
            'carrinho': [{
                'id': produto_id,
                'tamanho': 'P',
                'cor': 'Preto',
                'quantidade': 1,
            }],
        })
        pagina = client.get('/')
        _login_vendedora(client, admin_id)
        pedidos = client.get('/api/admin/pedidos')

    assert sincronizacao.status_code == 200
    assert pagina.status_code == 200
    html_pagina = pagina.get_data(as_text=True)
    assert 'script.js?v=58' in html_pagina
    assert 'id="checkoutButton" class="btn-checkout" aria-describedby="checkoutBlocker">' in html_pagina
    assert 'identificacaoModal' in html_pagina
    assert 'identificacaoClienteInicial' in html_pagina
    assert 'id="pixOrderTitle"' in html_pagina
    assert 'id="pixQrCodeImage"' in html_pagina
    assert 'id="pixCopyPasteCode"' in html_pagina
    assert 'id="pixNewOrderButton"' in html_pagina
    assert 'Maria Cliente' in html_pagina
    assert '81999999999' in html_pagina
    assert sincronizacao.get_json()['nome_cliente'] == 'Maria Cliente'
    assert sincronizacao.get_json()['whatsapp'] == '81999999999'
    visitante = next(pedido for pedido in pedidos.get_json() if pedido.get('is_guest_cart'))
    assert visitante['nome_cliente'] == 'Maria Cliente'
    assert visitante['cliente'] == 'Maria Cliente'
    assert visitante['whatsapp'] == '81999999999'
    assert visitante['whatsapp_formatado'] == '(81) 9 9999-9999'
    assert visitante['whatsapp_url'] == 'https://wa.me/5581999999999'
    with app.app_context():
        carrinho_visitante = CarrinhoVisitante.query.one()
        assert carrinho_visitante.nome_cliente == 'Maria Cliente'
        assert carrinho_visitante.whatsapp == '81999999999'


def test_identificacao_visitante_rejeita_nome_ou_whatsapp_invalido(recovery_app):
    app, (_, _, produto_id) = recovery_app
    identificacoes_invalidas = [
        {},
        {'nome': 'A', 'whatsapp': '(81) 9 9999-9999'},
        {'nome': 'Cliente', 'whatsapp': '(20) 9 9999-9999'},
        {'nome': 'Cliente', 'whatsapp': '(81) 8 9999-9999'},
        {'nome': 'Cliente', 'whatsapp': '(81) 99999-9999'},
    ]
    with app.test_client() as client:
        for identificacao in identificacoes_invalidas:
            resposta = client.post('/api/carrinho/visitante', json={
                **identificacao,
                'carrinho': [{
                    'id': produto_id,
                    'tamanho': 'P',
                    'cor': 'Preto',
                    'quantidade': 1,
                }],
            })
            assert resposta.status_code == 400
            assert not resposta.get_json()['sucesso']
            if not identificacao:
                assert resposta.get_json()['identificacao_necessaria'] is True

    with app.app_context():
        assert CarrinhoVisitante.query.count() == 0


def test_cliente_autenticado_pode_atualizar_identificacao_estrita(recovery_app):
    app, (_, usuario_id, _) = recovery_app
    with app.test_client() as client:
        login = client.post('/api/login', json={
            'nome': 'Cliente Recuperação',
            'whatsapp': '81999999999',
        })
        identificacao = client.post('/api/cliente/identificar', json={
            'nome': 'Cliente Atualizada',
            'whatsapp': '(11) 9 1234-5678',
        })

    assert login.get_json()['sucesso'] is True
    assert identificacao.status_code == 200
    with app.app_context():
        usuario = db.session.get(Usuario, usuario_id)
        assert usuario.nome == 'Cliente Atualizada'
        assert usuario.whatsapp == '11912345678'


def test_sacola_visitante_identificada_e_convertida_sem_card_duplicado(recovery_app):
    app, (admin_id, usuario_id, produto_id) = recovery_app
    with app.test_client() as client:
        sincronizacao_visitante = client.post('/api/carrinho/visitante', json={
            'nome': 'Cliente Visitante',
            'whatsapp': '(81) 9 9999-9999',
            'carrinho': [{
                'id': produto_id,
                'nome': 'Produto de recuperação',
                'tamanho': 'P',
                'cor': 'Preto',
                'preco': 1,
                'quantidade': 1,
            }],
        })
        login = client.post('/api/login', json={
            'nome': 'Cliente Recuperação',
            'whatsapp': '81999999999',
        })
        _login_vendedora(client, admin_id)
        identificado = client.get('/api/admin/pedidos')
        sincronizacao_conta = client.post('/api/carrinho/sync', json={
            'frete_tipo': 'Correios',
            'carrinho': sincronizacao_visitante.get_json()['carrinho'],
        })
        apos_conversao = client.get('/api/admin/pedidos')

    assert login.get_json()['sucesso'] is True
    assert any(
        pedido.get('is_guest_cart') and pedido['cliente'] == 'Cliente Recuperação'
        for pedido in identificado.get_json()
    )
    referencia_visitante = next(
        pedido['numero_pedido']
        for pedido in identificado.get_json()
        if pedido.get('is_guest_cart')
    )
    assert sincronizacao_conta.status_code == 200
    assert not any(pedido.get('is_guest_cart') for pedido in apos_conversao.get_json())
    assert sum(pedido['status'] == 'ABERTO' for pedido in apos_conversao.get_json()) == 1
    pedido_identificado = next(
        pedido for pedido in apos_conversao.get_json()
        if pedido['status'] == 'ABERTO'
    )
    assert pedido_identificado['referencia_visitante'] == referencia_visitante
    with app.app_context():
        visitante = CarrinhoVisitante.query.one()
        assert visitante.status == 'CONVERTIDO'
        assert visitante.nome_cliente == 'Cliente Recuperação'
        assert Pedido.query.filter_by(usuario_id=usuario_id, status='ABERTO').count() == 1


def test_sacola_visitante_vazia_ou_expirada_nao_aparece_no_painel(recovery_app):
    app, (admin_id, usuario_id, produto_id) = recovery_app
    item = {
        'id': produto_id,
        'nome': 'Produto de recuperação',
        'tamanho': 'P',
        'cor': 'Preto',
        'preco': 32.32,
        'quantidade': 1,
    }
    with app.app_context():
        db.session.add(Pedido(usuario_id=usuario_id, status='ABERTO', itens='[]'))
        db.session.commit()

    with app.test_client() as client:
        client.post('/api/carrinho/visitante', json={
            'nome': 'Cliente Visitante',
            'whatsapp': '(81) 9 9999-9999',
            'carrinho': [item],
        })
        vazia = client.post('/api/carrinho/visitante', json={'carrinho': []})
        _login_vendedora(client, admin_id)
        sem_itens = client.get('/api/admin/pedidos')

        with app.app_context():
            visitante = CarrinhoVisitante.query.one()
            visitante.status = 'ABERTO'
            visitante.itens = json.dumps([item])
            visitante.ultima_atividade_cliente_em = datetime.utcnow() - timedelta(minutes=46)
            visitante.data_atualizacao = datetime.utcnow()
            db.session.commit()

        expirado = client.get('/api/admin/pedidos')
        reaberto = client.post('/api/carrinho/visitante', json={
            'nome': 'Cliente Visitante',
            'whatsapp': '(81) 9 9999-9999',
            'carrinho': [item],
        })

    assert vazia.get_json()['sucesso'] is True
    assert not any(pedido.get('is_guest_cart') for pedido in sem_itens.get_json())
    assert not any(pedido.get('is_guest_cart') for pedido in expirado.get_json())
    assert reaberto.status_code == 200
    with app.app_context():
        visitantes = CarrinhoVisitante.query.order_by(CarrinhoVisitante.id).all()
        assert [visitante.status for visitante in visitantes] == ['ABANDONADO', 'ABERTO']
        assert visitantes[0].id != visitantes[1].id


def test_restauracao_automatica_nao_renova_inatividade_do_visitante(recovery_app):
    app, (_, _, produto_id) = recovery_app
    item = {
        'id': produto_id,
        'nome': 'Produto de recuperação',
        'tamanho': 'P',
        'cor': 'Preto',
        'quantidade': 1,
    }
    with app.test_client() as client:
        criado = client.post('/api/carrinho/visitante', json={
            'nome': 'Cliente Visitante',
            'whatsapp': '(81) 9 9999-9999',
            'carrinho': [item],
        })
        with app.app_context():
            carrinho = CarrinhoVisitante.query.one()
            atividade_original = datetime.utcnow() - timedelta(minutes=40)
            carrinho.ultima_atividade_cliente_em = atividade_original
            carrinho.data_atualizacao = atividade_original
            db.session.commit()

        restaurado = client.post('/api/carrinho/visitante', json={
            'carrinho': [item],
            'atividade_cliente': False,
        })

    assert criado.status_code == 200
    assert restaurado.status_code == 200
    with app.app_context():
        carrinho = CarrinhoVisitante.query.one()
        assert carrinho.ultima_atividade_cliente_em == atividade_original
        assert carrinho.data_atualizacao > atividade_original


def test_recuperacao_filtra_por_inatividade_e_bloqueia_whatsapp_ate_trinta(recovery_app):
    app, (admin_id, usuario_id, produto_id) = recovery_app
    with app.app_context():
        pedidos = [
            _novo_pedido(usuario_id, produto_id, 19),
            _novo_pedido(usuario_id, produto_id, 20),
            _novo_pedido(usuario_id, produto_id, 30, status='PAGAMENTO'),
        ]
        for pedido in pedidos:
            pedido.ultima_atividade_cliente_em = pedido.criado_em
        pedido_com_atividade_recente = _novo_pedido(usuario_id, produto_id, 90)
        pedido_com_atividade_recente.ultima_atividade_cliente_em = datetime.utcnow() - timedelta(minutes=5)
        pedidos.append(pedido_com_atividade_recente)
        db.session.add_all(pedidos)
        db.session.commit()
        id_20, id_30 = pedidos[1].id, pedidos[2].id

    with app.test_client() as client:
        _login_vendedora(client, admin_id)
        pagina = client.get('/admin/carrinhos-abandonados')
        resposta = client.get('/api/admin/carrinhos-abandonados')
        bloqueado = client.post(f'/api/admin/carrinhos-abandonados/{id_20}/lembrete-enviado', json={})
        liberado = client.post(f'/api/admin/carrinhos-abandonados/{id_30}/lembrete-enviado', json={})

    assert pagina.status_code == 200
    assert 'id="page-carrinhos-abandonados" class="page-section active"' in pagina.get_data(as_text=True)
    assert resposta.status_code == 200
    carrinhos = resposta.get_json()['carrinhos']
    assert {carrinho['id'] for carrinho in carrinhos} == {id_20, id_30}
    assert all(carrinho['minutos_decorridos'] >= 20 for carrinho in carrinhos)
    assert next(carrinho for carrinho in carrinhos if carrinho['id'] == id_30)['minutos_decorridos'] >= 30
    assert bloqueado.status_code == 409
    assert liberado.status_code == 200
    with app.app_context():
        assert db.session.get(Pedido, id_30).lembrete_enviado is True


def test_limpeza_de_quarenta_e_cinco_minutos_expira_por_inatividade_exceto_cartao(recovery_app):
    app, (_, usuario_id, produto_id) = recovery_app
    with app.app_context():
        pedidos = [
            _novo_pedido(usuario_id, produto_id, 50, status=status)
            for status in ('ABERTO', 'PAGAMENTO', 'PAGO')
        ]
        pedido_cartao = _novo_pedido(usuario_id, produto_id, 61)
        pedido_cartao.forma_pagamento = 'CARTAO_WHATSAPP'
        pedidos.append(pedido_cartao)
        pedidos[0].ultima_atividade_cliente_em = datetime.utcnow() - timedelta(minutes=46)
        pedidos[1].ultima_atividade_cliente_em = datetime.utcnow() - timedelta(minutes=46)
        pedido_criado_ha_muito_com_atividade_recente = _novo_pedido(usuario_id, produto_id, 90)
        pedido_criado_ha_muito_com_atividade_recente.ultima_atividade_cliente_em = datetime.utcnow()
        pedidos.append(pedido_criado_ha_muito_com_atividade_recente)
        pedido_recente_inativo = _novo_pedido(usuario_id, produto_id, 5)
        pedido_recente_inativo.ultima_atividade_cliente_em = datetime.utcnow() - timedelta(minutes=46)
        pedidos.append(pedido_recente_inativo)
        db.session.add_all(pedidos)
        produto = db.session.get(Produto, produto_id)
        variantes = json.loads(produto.variantes)
        variantes[0]['tamanhos'][0]['estoque'] = 7
        produto.variantes = json.dumps(variantes)
        db.session.commit()
        ids = [pedido.id for pedido in pedidos]

        limpar_carrinhos_abandonados()

        assert [db.session.get(Pedido, pedido_id).status for pedido_id in ids] == [
            'CANCELADO',
            'CANCELADO',
            'PAGO',
            'ABERTO',
            'ABERTO',
            'CANCELADO',
        ]
        estoque = json.loads(db.session.get(Produto, produto_id).variantes)[0]['tamanhos'][0]['estoque']
        assert estoque == 10


def test_cliente_recupera_pedido_pago_com_preco_estoque_e_historico_preservado(recovery_app):
    app, (_, usuario_id, produto_id) = recovery_app
    with app.app_context():
        pedido = _novo_pedido(usuario_id, produto_id, 5, status='PAGO')
        pedido.valor_total = 32.32
        db.session.add(pedido)
        db.session.commit()
        pedido_id = pedido.id
        usuario = db.session.get(Usuario, usuario_id)
        nome = usuario.nome
        whatsapp = usuario.whatsapp
        produto = db.session.get(Produto, produto_id)
        variantes = json.loads(produto.variantes)
        variantes[0]['tamanhos'][0]['preco'] = 35
        variantes[0]['tamanhos'][0]['estoque'] = 3
        produto.variantes = json.dumps(variantes)
        db.session.commit()

    with app.test_client() as client:
        client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        resposta = client.post(f'/api/pedidos/{pedido_id}/recuperar')

    assert resposta.status_code == 200
    dados = resposta.get_json()
    assert dados['sucesso'] is True
    assert dados['pedido_id'] != pedido_id
    assert dados['carrinho'][0]['preco'] == 35.35
    with app.app_context():
        original = db.session.get(Pedido, pedido_id)
        recuperado = db.session.get(Pedido, dados['pedido_id'])
        assert original.status == 'PAGO'
        assert recuperado.status == 'ABERTO'
        assert json.loads(recuperado.itens)[0]['preco'] == 35.35
        assert json.loads(db.session.get(Produto, produto_id).variantes)[0]['tamanhos'][0]['estoque'] == 2


def test_cliente_recuperacao_bloqueia_estoque_atual_insuficiente(recovery_app):
    app, (_, usuario_id, produto_id) = recovery_app
    with app.app_context():
        pedido = _novo_pedido(usuario_id, produto_id, 5, status='CANCELADO')
        db.session.add(pedido)
        db.session.commit()
        pedido_id = pedido.id
        usuario = db.session.get(Usuario, usuario_id)
        nome = usuario.nome
        whatsapp = usuario.whatsapp
        produto = db.session.get(Produto, produto_id)
        variantes = json.loads(produto.variantes)
        variantes[0]['tamanhos'][0]['estoque'] = 0
        produto.variantes = json.dumps(variantes)
        db.session.commit()

    with app.test_client() as client:
        client.post('/api/login', json={'nome': nome, 'whatsapp': whatsapp})
        resposta = client.post(f'/api/pedidos/{pedido_id}/recuperar')

    assert resposta.status_code == 409
    assert 'Estoque insuficiente' in resposta.get_json()['mensagem']
    with app.app_context():
        assert db.session.get(Pedido, pedido_id).status == 'CANCELADO'


def test_assinatura_onesignal_vincula_se_ao_usuario_e_envia_push(recovery_app):
    app, (_, usuario_id, _) = recovery_app
    with app.app_context():
        usuario = db.session.get(Usuario, usuario_id)
        pedido = _novo_pedido(usuario_id, 1, 30)
        db.session.add(pedido)
        db.session.commit()
        pedido_id = pedido.id
        app.config['ONESIGNAL_APP_ID'] = 'app-id-test'
        app.config['ONESIGNAL_REST_API_KEY'] = 'rest-key-test'
        app.config['PUBLIC_STORE_URL'] = 'https://leyly.example'

    with app.test_client() as client:
        resposta_login = client.post('/api/login', json={
            'nome': 'Cliente Recuperação',
            'whatsapp': '81999999999',
        })
        resposta_assinatura = client.post(
            '/api/onesignal/subscription',
            json={'subscription_id': 'subscription-id-test'},
        )

    assert resposta_login.status_code == 200
    assert resposta_login.get_json()['sucesso'] is True
    assert resposta_assinatura.status_code == 200
    assert resposta_assinatura.get_json()['sucesso'] is True
    with app.app_context():
        db.session.expire_all()
        usuario = db.session.get(Usuario, usuario_id)
        pedido = db.session.get(Pedido, pedido_id)
        assert usuario.onesignal_subscription_id == 'subscription-id-test'
        resposta_onesignal = SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {'id': 'notificacao-teste'},
        )
        with patch('app.routes.requests.post', return_value=resposta_onesignal) as enviar:
            resultado = enviar_notificacao_carrinho(usuario, pedido)
        assert resultado['id'] == 'notificacao-teste'
        payload = enviar.call_args.kwargs['json']
        assert payload['include_subscription_ids'] == ['subscription-id-test']
        assert payload['data']['pedido_id'] == pedido_id
