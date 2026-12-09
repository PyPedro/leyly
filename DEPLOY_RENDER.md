# Deploy no Render

## Antes de publicar

1. Crie um banco PostgreSQL persistente no Render, de preferência na mesma região do serviço web, e copie a Internal Database URL. Esse passo é obrigatório: pedidos, clientes e estoque não devem usar SQLite.
2. Crie ou atualize o serviço usando o Blueprint deste repositório (`render.yaml`). O plano `starter` e o disco persistente de 1 GB têm custo no Render.
3. Preencha as variáveis marcadas como secretas durante a configuração do Blueprint:
   - `DATABASE_URL`: Internal Database URL do PostgreSQL. Se ela estiver ausente ou apontar para SQLite, a aplicação recusará iniciar para evitar perda de pedidos.
   - `ADMIN_EMAIL` e `ADMIN_PASSWORD`: credenciais fortes para o painel inicial.
   - `MERCADO_PAGO_ACCESS_TOKEN`: token de produção do Mercado Pago.
   - `SUPERFRETE_TOKEN`: token de integração da conta SuperFrete.
4. Confirme `SECRET_KEY` (gerada pelo Render), `TZ=America/Recife`, `UPLOAD_DIR=/var/data/uploads`, `PESO_PRODUTO_GRAMAS=400` e `WHATSAPP_LOJA=5581999475717` nas variáveis do serviço. Configure também `PUBLIC_STORE_URL` como a URL HTTPS pública canônica da loja, sem barra final (por exemplo, `https://loja.exemplo.com`); ela é usada nos links canônicos, no compartilhamento, nos dados estruturados e na URL de notificação do Pix. Cadastre no painel do Mercado Pago a URL exata `https://loja.exemplo.com/api/mercadopago/webhook`, substituindo pelo valor configurado em `PUBLIC_STORE_URL`. O checkout Pix em produção não gera cobranças se essa URL estiver ausente ou inválida. O Blueprint configura `TZ` para o horário de Recife. O disk deve estar montado em `/var/data` para conter a pasta de uploads.
5. Faça o deploy e abra a loja. Na primeira requisição, o sistema cria as tabelas e o administrador inicial usando as credenciais configuradas.

O administrador só é criado automaticamente se ainda não existir nenhum registro e as duas variáveis `ADMIN_EMAIL` e `ADMIN_PASSWORD` estiverem definidas. Defina-as antes do primeiro acesso; alterar as variáveis depois não troca a senha de uma conta já criada.

## Login com Google

Crie um cliente OAuth do tipo aplicativo Web no Google Cloud Console. Cadastre como URI de redirecionamento autorizada `https://<dominio-da-loja>/login/google/callback` (use o domínio público configurado no Render) e defina `GOOGLE_CLIENT_ID` e `GOOGLE_CLIENT_SECRET` nas variáveis do serviço. O botão “Continuar com Google” só aparece quando as duas variáveis estão configuradas. O primeiro login cria a conta; se já existir uma conta com o mesmo e-mail verificado, ela é vinculada ao Google.

## Recuperação de carrinhos e notificações push

Para habilitar notificações, configure `ONESIGNAL_APP_ID` e `ONESIGNAL_REST_API_KEY` nas variáveis do serviço e cadastre o domínio público no OneSignal. Clientes autenticados podem autorizar os lembretes na gaveta do carrinho; a assinatura fica vinculada à conta. A rota `/admin/carrinhos-abandonados` mostra pedidos abertos há pelo menos 20 minutos, e libera o contato pelo WhatsApp aos 30 minutos. O envio pelo WhatsApp registra `lembrete_enviado` no pedido.

A função `enviar_notificacao_carrinho(usuario, pedido)` em `app/routes.py` envia o push para uma assinatura autorizada. Para disparos automáticos, invoque essa função a partir do agendador/worker operacional com a política de frequência desejada; o processo Gunicorn da aplicação não executa tarefas agendadas.

## Importar estoque inicial

Depois de publicar o código, abra o Shell do serviço Web no Render e execute primeiro a validação:

```powershell
python -m scripts.importar_estoque
```

O comando confere as 38 referências com o catálogo existente e não grava dados. Referências existentes são atualizadas; produtos ausentes são planejados para criação. Referências ambíguas interrompem a carga. Produtos novos ficam sem preço e sem imagem própria até que os dados sejam completados; aparecem como “Preço pendente no estoque” e não podem ser adicionados ao pedido. Cadastre os preços pelo estoque do admin antes de vender esses itens. Após conferir a lista de correspondências/criações, execute uma única vez:

```powershell
python -m scripts.importar_estoque --apply
```

A carga atualiza cores, tamanhos e quantidades, preserva imagens e preços de produtos existentes, cria os ausentes sem preço e sem imagem, e registra sua execução para impedir reaplicação acidental.

## Persistência e pagamentos

O PostgreSQL guarda produtos, clientes e pedidos. As imagens enviadas pelo painel são gravadas em `/var/data/uploads`, dentro do disk persistente montado em `/var/data`. Mantenha `UPLOAD_DIR` dentro do `mountPath` do disk; sem um disk montado em `/var/data` ou em um diretório pai de uploads, os arquivos ficam no sistema efêmero do serviço. Os arquivos estáticos incluídos no repositório continuam sendo servidos normalmente.

O checkout não consulta frete nem solicita CEP: o total cobrado inclui somente os produtos, e o custo de envio é combinado e pago à parte. Para emitir etiquetas depois do pedido, configure `SUPERFRETE_TOKEN`, mantenha um endereço principal completo cadastrado na conta SuperFrete e informe o endereço de entrega do pedido no painel; essa operação administrativa continua exigindo CEP. A primeira emissão compra o frete e debita o saldo SuperFrete; novas impressões reutilizam o envio já criado. As dimensões-padrão são `10 x 20 x 30 cm` e podem ser ajustadas por `SUPERFRETE_PACKAGE_HEIGHT_CM`, `SUPERFRETE_PACKAGE_WIDTH_CM` e `SUPERFRETE_PACKAGE_LENGTH_CM`. Tokens Mercado Pago `TEST-` abrem o checkout sandbox e precisam de uma conta compradora de teste. Para receber pagamentos reais, configure o token de produção `APP_USR-` em `MERCADO_PAGO_ACCESS_TOKEN`; o sistema então usa o checkout de produção. `WHATSAPP_LOJA` deve conter o número da loja com código do país, apenas dígitos (`5581999475717`).

Não use o SQLite local como banco de produção: o sistema de arquivos do serviço web é efêmero e não é compartilhado entre instâncias.