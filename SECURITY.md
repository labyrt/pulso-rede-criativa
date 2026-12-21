# Política de segurança

## Como relatar

Não abra uma issue pública para vulnerabilidades. Envie um relato privado ao mantenedor do repositório, incluindo impacto, passos de reprodução e uma correção sugerida quando possível.

## Modelo de proteção

- Senhas usam Argon2 como algoritmo preferencial.
- MFA opcional (TOTP, aplicativo autenticador) por usuário: o segredo é cifrado em repouso com Fernet, códigos de recuperação de uso único são guardados só como hash, códigos TOTP não podem ser reutilizados e tentativas erradas repetidas bloqueiam a verificação temporariamente. Login com senha, login social e handoff nativo passam pela verificação quando o MFA está ativo; tokens de API existentes são revogados ao ativar ou desativar o MFA, e um token de API deve ser tratado como credencial equivalente a uma sessão verificada.
- Endurecimento do MFA: ativar, desativar e regenerar códigos de recuperação exigem a senha atual (quando a conta tem senha) mais um código válido, com o mesmo bloqueio por tentativas; a configuração pendente expira em 15 minutos; a verificação roda sob trava de linha para impedir replay e corrida no contador de tentativas; comparações de código são em tempo constante. "Lembrar este dispositivo" (30 dias, opcional) guarda só o hash de um token aleatório no servidor e um cookie `HttpOnly`/`SameSite=Lax` (e `Secure` em produção) no navegador; ele pula apenas a segunda etapa, nunca a senha, é vinculado à conta e é revogado ao desativar o MFA, trocar a senha ou pelo botão de esquecer dispositivos. Eventos de segurança do MFA (ativação, falhas, bloqueio, uso de recuperação, dispositivo lembrado, reset administrativo) ficam em trilha de auditoria sem segredos e sem IP/navegador em texto puro (só hashes com chave).
- Recuperação assistida de MFA é feita pela operação com `python manage.py reset_mfa <usuário>`, com confirmação e registro em auditoria, depois de verificar a identidade fora do sistema. `python manage.py cleanup_mfa` remove setups expirados, dispositivos vencidos e registros antigos.
- "Esqueci minha senha": link de redefinição com token do Django (expira em 1 hora, `PASSWORD_RESET_TIMEOUT`, e é de uso único por ser derivado do hash da senha), resposta sempre genérica sem revelar se o e-mail existe, throttling de autenticação nas solicitações e na confirmação, e auditoria dos eventos de solicitação/conclusão sem segredos. Redefinir revoga tokens de API e dispositivos lembrados, as outras sessões expiram pelo vínculo com o hash da senha, e o MFA **não** é desativado. As rotas padrão de reset do allauth redirecionam para esse fluxo único. Em produção no Render gratuito, o envio é pela API HTTPS transacional da Brevo (porta 443), porque o Render bloqueia SMTP de saída nas portas 25/465/587 em serviços web gratuitos e o envio por SMTP travaria até o timeout: definir `BREVO_API_KEY` (chave de API gerada na Brevo em Configurações → SMTP e API → aba Chaves API, não a chave SMTP) e `DEFAULT_FROM_EMAIL` com remetente verificado seleciona esse backend automaticamente, com timeout curto configurável (`BREVO_API_TIMEOUT`, padrão 10s) e erro de entrega apenas no log do servidor, sem expor a chave e sem mudar a resposta genérica. SMTP (`EMAIL_BACKEND`, `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `EMAIL_USE_TLS`/`EMAIL_USE_SSL`) e console continuam como alternativas onde a porta é liberada e em desenvolvimento; sem nenhuma configuração, nenhum e-mail é entregue.
- Sessões usam cookies `HttpOnly`, `SameSite=Lax` e `Secure` em produção.
- Toda mutação feita pelo navegador exige CSRF.
- API tem throttling distinto para autenticação, publicação e IA.
- Cabeçalhos CSP, HSTS, X-Frame-Options e Permissions-Policy reduzem superfícies do navegador.
- Mensagens e chaves Pix são cifradas em repouso com Fernet.
- Segredos só são aceitos por variáveis de ambiente.
- Autorização de objeto impede editar posts e conversas de terceiros.
- Uploads são validados no backend, limitados a 8 MB e restritos a JPG, PNG e WebP.
- Em produção, a mídia é enviada ao provedor configurado por `CLOUDINARY_URL`; o segredo nunca chega ao navegador.

## Limites honestos

Passkey/WebAuthn ainda **não** está implementado. O caminho avaliado é adotar o módulo `allauth.mfa` do django-allauth (extra `mfa`, que traz a dependência `fido2`) como método adicional ao TOTP atual, o que exige: adicionar a dependência, migrar/conviver com o modelo de autenticadores do allauth sem enfraquecer o fluxo customizado de login, cerimônias de registro/autenticação com RP ID e origem corretos em produção, interface de gerenciamento de passkeys e testes com autenticador virtual. Fazer isso pela metade (sem attestation/verificação completas) criaria falsa sensação de segurança, por isso ficou como plano documentado em vez de implementação parcial.

A proteção das mensagens é **criptografia em repouso**, e não criptografia ponta a ponta. O servidor precisa decifrar o conteúdo para entregar a participantes autenticados. Antes de um lançamento comercial, o projeto ainda requer auditoria independente, política LGPD, moderação, backups testados, observabilidade, antivírus para uploads e um provedor TURN autenticado para chamadas WebRTC.

## Contas duplicadas e login social

- Conectar login social (GitHub/Google com e-mail verificado igual ao da conta) entra na conta existente e **nunca** invalida a senha dela: o adaptador do allauth preserva o hash existente, porque o `save_user` padrão do allauth chama `set_unusable_password()` sem distinguir conta nova de conta existente. Conta social nova nasce sem senha utilizável, com e-mail normalizado em minúsculas.
- "Esqueci minha senha" funciona também para conta sem senha utilizável (só social, ou senha invalidada por bug antigo de vinculação): o link vai só para o e-mail cadastrado, a resposta continua genérica, o token é de uso único e confirmar define uma senha nova sem desativar o MFA. Entre duplicatas de caixa do mesmo e-mail, login e reset preferem a conta com senha utilizável e depois a mais antiga.
- Diagnóstico somente leitura: `python manage.py check_duplicate_accounts` lista e-mails com mais de uma conta (ignorando caixa) e contas só sociais sem senha. Unificar duas contas com conteúdo (posts, seguidores, mensagens, Pix, MFA) é operação manual e auditada, nunca automática: verificar a identidade fora do sistema, escolher a conta principal (a que tem senha/conteúdo), mover a `SocialAccount` para ela, transferir ou descartar o conteúdo da duplicata com registro, e só então desativar a duplicata. Não apagar conta duplicada sem esse registro.
