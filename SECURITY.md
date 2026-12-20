# Política de segurança

## Como relatar

Não abra uma issue pública para vulnerabilidades. Envie um relato privado ao mantenedor do repositório, incluindo impacto, passos de reprodução e uma correção sugerida quando possível.

## Modelo de proteção

- Senhas usam Argon2 como algoritmo preferencial.
- MFA opcional (TOTP, aplicativo autenticador) por usuário: o segredo é cifrado em repouso com Fernet, códigos de recuperação de uso único são guardados só como hash, códigos TOTP não podem ser reutilizados e tentativas erradas repetidas bloqueiam a verificação temporariamente. Login com senha, login social e handoff nativo passam pela verificação quando o MFA está ativo; tokens de API existentes são revogados ao ativar ou desativar o MFA, e um token de API deve ser tratado como credencial equivalente a uma sessão verificada.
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

A proteção das mensagens é **criptografia em repouso**, e não criptografia ponta a ponta. O servidor precisa decifrar o conteúdo para entregar a participantes autenticados. Antes de um lançamento comercial, o projeto ainda requer auditoria independente, política LGPD, moderação, backups testados, observabilidade, antivírus para uploads e um provedor TURN autenticado para chamadas WebRTC.
