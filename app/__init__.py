import gzip
import json
import os
import shutil
from datetime import timedelta

from flask import Flask, request
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager
from sqlalchemy import inspect, text
from authlib.integrations.flask_client import OAuth
from werkzeug.security import generate_password_hash

db = SQLAlchemy()
login_manager = LoginManager()
oauth = OAuth()

def validar_disco_persistente_uploads(diretorio_uploads, em_producao):
    diretorio = os.path.abspath(diretorio_uploads)
    while em_producao and not os.path.ismount(diretorio):
        diretorio_pai = os.path.dirname(diretorio)
        if diretorio_pai == diretorio:
            raise RuntimeError(
                f'O disco persistente do Render não está montado em {diretorio_uploads} '
                'ou em um diretório pai. Configure o mountPath do disco para conter UPLOAD_DIR.'
            )
        diretorio = diretorio_pai

def configurar_diretorio_uploads(diretorio_estatico, diretorio_persistente, migrar_existentes=False):
    os.makedirs(diretorio_persistente, exist_ok=True)
    if os.path.realpath(diretorio_estatico) == os.path.realpath(diretorio_persistente):
        return

    if os.path.lexists(diretorio_estatico):
        if os.path.islink(diretorio_estatico):
            if os.path.realpath(diretorio_estatico) != os.path.realpath(diretorio_persistente):
                raise RuntimeError(f'{diretorio_estatico} precisa ser um link para UPLOAD_DIR.')
            return
        if not os.path.isdir(diretorio_estatico):
            raise RuntimeError(f'{diretorio_estatico} precisa ser um link para UPLOAD_DIR.')
        if not migrar_existentes:
            raise RuntimeError(f'{diretorio_estatico} precisa ser um link para UPLOAD_DIR.')

        for raiz, _, arquivos in os.walk(diretorio_estatico):
            relativo = os.path.relpath(raiz, diretorio_estatico)
            destino = diretorio_persistente if relativo == '.' else os.path.join(diretorio_persistente, relativo)
            os.makedirs(destino, exist_ok=True)
            for arquivo in arquivos:
                origem_arquivo = os.path.join(raiz, arquivo)
                destino_arquivo = os.path.join(destino, arquivo)
                if not os.path.exists(destino_arquivo):
                    shutil.copy2(origem_arquivo, destino_arquivo)
        shutil.rmtree(diretorio_estatico)

    os.symlink(diretorio_persistente, diretorio_estatico, target_is_directory=True)

def create_app():
    app = Flask(__name__)
    em_producao = bool(os.environ.get('RENDER') or os.environ.get('RENDER_SERVICE_ID'))
    secret_key = os.environ.get('SECRET_KEY')
    if em_producao and not secret_key:
        raise RuntimeError('Defina SECRET_KEY nas variáveis de ambiente antes de iniciar em produção.')

    database_url = os.environ.get('DATABASE_URL', 'sqlite:///leyly.db')
    if em_producao and not database_url.startswith(('postgres://', 'postgresql://', 'postgresql+psycopg://')):
        raise RuntimeError('Em produção, DATABASE_URL deve apontar para um banco PostgreSQL persistente do Render.')
    if database_url.startswith('postgres://'):
        database_url = database_url.replace('postgres://', 'postgresql+psycopg://', 1)
    elif database_url.startswith('postgresql://'):
        database_url = database_url.replace('postgresql://', 'postgresql+psycopg://', 1)

    app.config['SECRET_KEY'] = secret_key or 'leyly-local-development-key'
    app.config['SQLALCHEMY_DATABASE_URI'] = database_url
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {'pool_pre_ping': True, 'pool_recycle': 1800}
    app.config['PIX_EXPIRACAO_MINUTOS'] = max(1, int(os.environ.get('PIX_EXPIRACAO_MINUTOS', '45')))
    app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 86400
    app.config['UPLOAD_FOLDER'] = os.path.abspath(os.environ.get('UPLOAD_DIR') or os.path.join(app.static_folder, 'uploads'))
    app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024
    app.config['MERCADO_PAGO_ACCESS_TOKEN'] = os.environ.get('MERCADO_PAGO_ACCESS_TOKEN', '')
    app.config['WHATSAPP_LOJA'] = os.environ.get('WHATSAPP_LOJA', '5581999475717')
    app.config['PESO_PRODUTO_GRAMAS'] = int(os.environ.get('PESO_PRODUTO_GRAMAS', '400'))
    app.config['SUPERFRETE_TOKEN'] = os.environ.get('SUPERFRETE_TOKEN') or os.environ.get('SUPERFRETE_API_TOKEN', '')
    app.config['SUPERFRETE_BASE_URL'] = os.environ.get('SUPERFRETE_BASE_URL', 'https://api.superfrete.com').rstrip('/')
    app.config['SUPERFRETE_EMAIL'] = os.environ.get('SUPERFRETE_EMAIL', '')
    app.config['SUPERFRETE_SENDER_NAME'] = os.environ.get('SUPERFRETE_SENDER_NAME', '')
    app.config['SUPERFRETE_PACKAGE_HEIGHT_CM'] = float(os.environ.get('SUPERFRETE_PACKAGE_HEIGHT_CM', '10'))
    app.config['SUPERFRETE_PACKAGE_WIDTH_CM'] = float(os.environ.get('SUPERFRETE_PACKAGE_WIDTH_CM', '20'))
    app.config['SUPERFRETE_PACKAGE_LENGTH_CM'] = float(os.environ.get('SUPERFRETE_PACKAGE_LENGTH_CM', '30'))
    app.config['GOOGLE_CLIENT_ID'] = os.environ.get('GOOGLE_CLIENT_ID', '')
    app.config['GOOGLE_CLIENT_SECRET'] = os.environ.get('GOOGLE_CLIENT_SECRET', '')
    app.config['GOOGLE_LOGIN_ENABLED'] = bool(app.config['GOOGLE_CLIENT_ID'] and app.config['GOOGLE_CLIENT_SECRET'])
    app.config['ONESIGNAL_APP_ID'] = os.environ.get('ONESIGNAL_APP_ID', '')
    app.config['ONESIGNAL_REST_API_KEY'] = os.environ.get('ONESIGNAL_REST_API_KEY', '')
    app.config['PUBLIC_STORE_URL'] = os.environ.get('PUBLIC_STORE_URL', '').rstrip('/')
    app.config['IS_RENDER'] = em_producao
    app.config['ADMIN_EMAIL'] = os.environ.get('ADMIN_EMAIL') or ('' if em_producao else 'admin@leyly.com')
    app.config['ADMIN_PASSWORD'] = os.environ.get('ADMIN_PASSWORD') or ('' if em_producao else 'admin123')

    static_upload_folder = os.path.join(app.static_folder, 'uploads')
    validar_disco_persistente_uploads(app.config['UPLOAD_FOLDER'], em_producao)
    configurar_diretorio_uploads(static_upload_folder, app.config['UPLOAD_FOLDER'], migrar_existentes=em_producao)

    db.init_app(app)
    oauth.init_app(app)
    google_oauth = None
    if app.config['GOOGLE_LOGIN_ENABLED']:
        google_oauth = oauth.register(
            name='google',
            client_id=app.config['GOOGLE_CLIENT_ID'],
            client_secret=app.config['GOOGLE_CLIENT_SECRET'],
            server_metadata_url='https://accounts.google.com/.well-known/openid-configuration',
            client_kwargs={'scope': 'openid email profile'},
        )
    app.extensions['google_oauth'] = google_oauth
    login_manager.init_app(app)
    login_manager.login_view = 'main.index'

    with app.app_context():
        @login_manager.user_loader
        def load_user(user_id):
            from app.models import Usuario
            return db.session.get(Usuario, int(user_id))

        from app.routes import main_bp
        app.register_blueprint(main_bp)

        with app.app_context():
            db.create_all()
            colunas_admin = {coluna['name'] for coluna in inspect(db.engine).get_columns('admin')}
            if 'tipo_acesso' not in colunas_admin:
                with db.engine.begin() as conexao:
                    conexao.execute(text(
                        "ALTER TABLE admin ADD COLUMN tipo_acesso VARCHAR(20) NOT NULL DEFAULT 'admin'"
                    ))
            colunas_movimento = {
                coluna['name'] for coluna in inspect(db.engine).get_columns('estoque_movimento')
            }
            with db.engine.begin() as conexao:
                colunas_historico = {
                    'descricao': 'VARCHAR(255)',
                    'usuario': 'VARCHAR(120)',
                    'estoque_anterior': 'INTEGER',
                    'qtde_alterada': 'INTEGER',
                    'estoque_novo': 'INTEGER',
                    'data_criacao': 'TIMESTAMP',
                }
                for coluna, tipo in colunas_historico.items():
                    if coluna not in colunas_movimento:
                        conexao.execute(text(
                            f'ALTER TABLE estoque_movimento ADD COLUMN {coluna} {tipo}'
                        ))
                conexao.execute(text(
                    'UPDATE estoque_movimento SET data_criacao = data_movimento '
                    'WHERE data_criacao IS NULL'
                ))
            from app.models import Admin
            if Admin.query.count() == 0 and app.config['ADMIN_EMAIL'] and app.config['ADMIN_PASSWORD']:
                db.session.add(Admin(email=app.config['ADMIN_EMAIL'], senha=generate_password_hash(app.config['ADMIN_PASSWORD'], method='pbkdf2:sha256')))
                db.session.commit()

            colunas_usuario = {coluna['name'] for coluna in inspect(db.engine).get_columns('usuario')}
        if 'cliente_especial' not in colunas_usuario:
            with db.engine.begin() as conexao:
                conexao.execute(text('ALTER TABLE usuario ADD COLUMN cliente_especial BOOLEAN NOT NULL DEFAULT FALSE'))
        if 'pedido_sem_minimo' not in colunas_usuario:
            with db.engine.begin() as conexao:
                conexao.execute(text('ALTER TABLE usuario ADD COLUMN pedido_sem_minimo BOOLEAN NOT NULL DEFAULT FALSE'))
        if 'google_sub' not in colunas_usuario:
            with db.engine.begin() as conexao:
                conexao.execute(text('ALTER TABLE usuario ADD COLUMN google_sub VARCHAR(255)'))
        if 'onesignal_subscription_id' not in colunas_usuario:
            with db.engine.begin() as conexao:
                conexao.execute(text('ALTER TABLE usuario ADD COLUMN onesignal_subscription_id VARCHAR(255)'))
        with db.engine.begin() as conexao:
            conexao.execute(text(
                'CREATE UNIQUE INDEX IF NOT EXISTS uq_usuario_google_sub '
                'ON usuario (google_sub) WHERE google_sub IS NOT NULL'
            ))

        colunas_produto = {coluna['name'] for coluna in inspect(db.engine).get_columns('produto')}
        with db.engine.begin() as conexao:
            if 'promocao' not in colunas_produto:
                conexao.execute(text('ALTER TABLE produto ADD COLUMN promocao BOOLEAN NOT NULL DEFAULT FALSE'))
            if 'desconto_tipo' not in colunas_produto:
                conexao.execute(text('ALTER TABLE produto ADD COLUMN desconto_tipo VARCHAR(20)'))
            if 'desconto_valor' not in colunas_produto:
                conexao.execute(text('ALTER TABLE produto ADD COLUMN desconto_valor FLOAT'))
            if 'ativo' not in colunas_produto:
                conexao.execute(text('ALTER TABLE produto ADD COLUMN ativo BOOLEAN NOT NULL DEFAULT TRUE'))
            for coluna in ('comprimento_cm', 'largura_cm', 'altura_cm'):
                if coluna not in colunas_produto:
                    conexao.execute(text(f'ALTER TABLE produto ADD COLUMN {coluna} FLOAT'))
            if 'peso_gramas' not in colunas_produto:
                conexao.execute(text('ALTER TABLE produto ADD COLUMN peso_gramas INTEGER'))
            for coluna in ('preco_p', 'preco_m', 'preco_g', 'preco_gg'):
                if coluna not in colunas_produto:
                    conexao.execute(text(f'ALTER TABLE produto ADD COLUMN {coluna} FLOAT'))
            if 'grade' not in colunas_produto:
                conexao.execute(text('ALTER TABLE produto ADD COLUMN grade TEXT'))
            if 'cores' not in colunas_produto:
                conexao.execute(text('ALTER TABLE produto ADD COLUMN cores TEXT'))
            if 'variantes' not in colunas_produto:
                conexao.execute(text('ALTER TABLE produto ADD COLUMN variantes TEXT'))
            if 'categoria' not in colunas_produto:
                conexao.execute(text('ALTER TABLE produto ADD COLUMN categoria VARCHAR(60)'))

        colunas_pedido = {coluna['name'] for coluna in inspect(db.engine).get_columns('pedido')}
        with db.engine.begin() as conexao:
            if 'criado_em' not in colunas_pedido:
                conexao.execute(text('ALTER TABLE pedido ADD COLUMN criado_em TIMESTAMP'))
                conexao.execute(text(
                    'UPDATE pedido SET criado_em = COALESCE(data_atualizacao, CURRENT_TIMESTAMP) '
                    'WHERE criado_em IS NULL'
                ))
            if 'superfrete_order_id' not in colunas_pedido:
                conexao.execute(text('ALTER TABLE pedido ADD COLUMN superfrete_order_id VARCHAR(100)'))
            if 'superfrete_tracking' not in colunas_pedido:
                conexao.execute(text('ALTER TABLE pedido ADD COLUMN superfrete_tracking VARCHAR(50)'))
            if 'numero_separacao' not in colunas_pedido:
                conexao.execute(text('ALTER TABLE pedido ADD COLUMN numero_separacao INTEGER'))
                pedidos_confirmados = conexao.execute(text(
                    "SELECT id FROM pedido WHERE status IN ('PAGO', 'SEPARACAO', 'ENVIADO', 'CONCLUIDO') ORDER BY id ASC"
                )).all()
                for numero, (pedido_id,) in enumerate(pedidos_confirmados, start=1):
                    conexao.execute(text(
                        'UPDATE pedido SET numero_separacao = :numero WHERE id = :pedido_id'
                    ), {'numero': numero, 'pedido_id': pedido_id})
            if 'nome_cliente' not in colunas_pedido:
                conexao.execute(text('ALTER TABLE pedido ADD COLUMN nome_cliente VARCHAR(100)'))
            if 'observacao' not in colunas_pedido:
                conexao.execute(text('ALTER TABLE pedido ADD COLUMN observacao TEXT'))
            if 'frete_estimado' not in colunas_pedido:
                conexao.execute(text('ALTER TABLE pedido ADD COLUMN frete_estimado FLOAT NOT NULL DEFAULT 0'))
            if 'forma_pagamento' not in colunas_pedido:
                conexao.execute(text("ALTER TABLE pedido ADD COLUMN forma_pagamento VARCHAR(50) NOT NULL DEFAULT 'MERCADO_PAGO'"))
            if 'frete_estimado' not in colunas_pedido or 'forma_pagamento' not in colunas_pedido:
                from app.models import Pedido, recalcular_total_pedido

                pedidos_legados = conexao.execute(text('SELECT id, itens, valor_total FROM pedido')).all()
                for pedido_id, itens_json, valor_total in pedidos_legados:
                    try:
                        pedido_legado = Pedido(
                            itens=itens_json,
                            frete_estimado=0,
                            frete_tipo='Correios',
                        )
                        subtotal, _ = recalcular_total_pedido(pedido_legado)
                        total_antigo = float(valor_total or 0)
                    except (AttributeError, TypeError, ValueError, json.JSONDecodeError):
                        continue
                    frete_estimado = max(0, round(total_antigo - subtotal, 2))
                    conexao.execute(text(
                        'UPDATE pedido SET valor_total = :subtotal, frete_estimado = :frete '
                        'WHERE id = :pedido_id'
                    ), {'subtotal': round(subtotal, 2), 'frete': frete_estimado, 'pedido_id': pedido_id})
            if 'data_pagamento' not in colunas_pedido:
                conexao.execute(text('ALTER TABLE pedido ADD COLUMN data_pagamento TIMESTAMP'))
                conexao.execute(text(
                    "UPDATE pedido SET data_pagamento = data_atualizacao "
                    "WHERE status IN ('PAGO', 'SEPARACAO', 'ENVIADO', 'CONCLUIDO')"
                ))
            if 'payment_id' not in colunas_pedido:
                conexao.execute(text('ALTER TABLE pedido ADD COLUMN payment_id VARCHAR(100)'))
            if 'valor_total_pix' not in colunas_pedido:
                conexao.execute(text('ALTER TABLE pedido ADD COLUMN valor_total_pix FLOAT'))
            if 'pix_ativo' not in colunas_pedido:
                conexao.execute(text(
                    'ALTER TABLE pedido ADD COLUMN pix_ativo BOOLEAN NOT NULL DEFAULT FALSE'
                ))
            if 'pix_expira_em' not in colunas_pedido:
                conexao.execute(text('ALTER TABLE pedido ADD COLUMN pix_expira_em TIMESTAMP'))
            if 'pix_expirado_em' not in colunas_pedido:
                conexao.execute(text('ALTER TABLE pedido ADD COLUMN pix_expirado_em TIMESTAMP'))
            referencia_pix_legada = (
                'COALESCE(ultima_atividade_cliente_em, data_atualizacao, criado_em)'
                if 'ultima_atividade_cliente_em' in colunas_pedido
                else 'COALESCE(data_atualizacao, criado_em)'
            )
            pedidos_pix_legados = conexao.execute(text(
                f"SELECT id, {referencia_pix_legada} "
                "FROM pedido WHERE status = 'PAGAMENTO' "
                "AND forma_pagamento = 'MERCADO_PAGO' AND payment_id IS NOT NULL "
                "AND pix_ativo = FALSE AND pix_expirado_em IS NULL"
            )).all()
            for pedido_id, data_referencia_pix in pedidos_pix_legados:
                data_expiracao_pix = data_referencia_pix + timedelta(
                    minutes=app.config['PIX_EXPIRACAO_MINUTOS']
                )
                conexao.execute(text(
                    'UPDATE pedido SET pix_ativo = TRUE, pix_expira_em = :expira_em '
                    'WHERE id = :pedido_id'
                ), {
                    'expira_em': data_expiracao_pix,
                    'pedido_id': pedido_id,
                })
            if 'lembrete_enviado' not in colunas_pedido:
                conexao.execute(text('ALTER TABLE pedido ADD COLUMN lembrete_enviado BOOLEAN NOT NULL DEFAULT FALSE'))
            if 'ultima_atividade_cliente_em' not in colunas_pedido:
                conexao.execute(text(
                    'ALTER TABLE pedido ADD COLUMN ultima_atividade_cliente_em TIMESTAMP'
                ))
                conexao.execute(text(
                    'UPDATE pedido SET ultima_atividade_cliente_em = '
                    'COALESCE(data_atualizacao, criado_em)'
                ))
            conexao.execute(text(
                'CREATE INDEX IF NOT EXISTS ix_pedido_payment_id ON pedido (payment_id)'
            ))
            for coluna in ('status', 'criado_em', 'data_pagamento', 'usuario_id'):
                conexao.execute(text(
                    f'CREATE INDEX IF NOT EXISTS ix_pedido_{coluna} ON pedido ({coluna})'
                ))

        tabelas = set(inspect(db.engine).get_table_names())
        if 'item_pedido' in tabelas:
            colunas_item_pedido = {
                coluna['name']
                for coluna in inspect(db.engine).get_columns('item_pedido')
            }
            with db.engine.begin() as conexao:
                for coluna in ('pedido_id', 'produto_id'):
                    if coluna in colunas_item_pedido:
                        conexao.execute(text(
                            f'CREATE INDEX IF NOT EXISTS ix_item_pedido_{coluna} '
                            f'ON item_pedido ({coluna})'
                        ))

        colunas_carrinho_visitante = {
            coluna['name']
            for coluna in inspect(db.engine).get_columns('carrinho_visitante')
        }
        if 'whatsapp' not in colunas_carrinho_visitante:
            with db.engine.begin() as conexao:
                conexao.execute(text(
                    'ALTER TABLE carrinho_visitante ADD COLUMN whatsapp VARCHAR(20)'
                ))
        if 'ultima_atividade_cliente_em' not in colunas_carrinho_visitante:
            with db.engine.begin() as conexao:
                conexao.execute(text(
                    'ALTER TABLE carrinho_visitante ADD COLUMN ultima_atividade_cliente_em TIMESTAMP'
                ))
                conexao.execute(text(
                    'UPDATE carrinho_visitante SET ultima_atividade_cliente_em = '
                    'COALESCE(data_atualizacao, criado_em)'
                ))

        duplicados = db.session.execute(text(
            "SELECT lower(trim(codigo)), COUNT(*) FROM produto "
            "WHERE codigo IS NOT NULL AND trim(codigo) <> '' "
            "GROUP BY lower(trim(codigo)) HAVING COUNT(*) > 1"
        )).all()
        if duplicados:
            app.logger.warning('Indice de referencia unica nao criado: existem referencias duplicadas legadas.')
        else:
            try:
                with db.engine.begin() as conexao:
                    conexao.execute(text(
                        'CREATE UNIQUE INDEX IF NOT EXISTS uq_produto_codigo_normalizado '
                        'ON produto (lower(trim(codigo))) '
                        "WHERE codigo IS NOT NULL AND trim(codigo) <> ''"
                    ))
            except Exception:
                app.logger.exception('Nao foi possivel criar o indice unico de referencias de produto.')

    @app.after_request
    def comprimir_json_api(resposta):
        if not resposta.is_json or resposta.status_code in (204, 304):
            return resposta
        resposta.vary.add('Accept-Encoding')
        if (
            'Content-Encoding' in resposta.headers
            or request.accept_encodings.quality('gzip') <= 0
            or resposta.content_length is None
            or resposta.content_length <= 1024
        ):
            return resposta

        resposta.set_data(gzip.compress(resposta.get_data(), compresslevel=6, mtime=0))
        resposta.headers['Content-Encoding'] = 'gzip'
        resposta.headers.pop('Content-Length', None)
        resposta.headers.pop('ETag', None)
        return resposta

    return app