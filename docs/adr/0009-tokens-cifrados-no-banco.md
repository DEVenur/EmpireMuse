# ADR-0009: Tokens de terceiros cifrados no banco (AES-256-GCM, chave fora do banco)

**Data**: 2026-12-23
**Status**: Aceito
**Decisores**: Dono do projeto (aprovação em 2026-12-23), MAESTRO, Equipe de Engenharia EmpireMuse

## Contexto

O bot guarda credenciais de terceiros em texto puro: por pessoa, em `global.users`, o `token` do RPC e o `lastfm.sessionkey` (que
publica scrobbles na conta Last.fm da pessoa); e, em `global.global` (documento `youtube_data`), o refresh token do YouTube de cada conta
Google ligada pelo dono. Quem lê o banco (Mongo ou os arquivos do TinyMongo), um dump ou um backup, usa essas credenciais direto.

## Decisão

Esses valores são cifrados na aplicação, dentro de `utils/db.py`, antes de ir ao banco, e decifrados na leitura. O resto do código só vê o
texto puro, e o cache guarda o texto puro, nunca o cifrado.

- **Algoritmo**: AES-256-GCM (`cryptography`, Apache-2.0 OR BSD-3-Clause, PyCA), nonce aleatório de 12 bytes a cada cifra. O dado
  associado (AAD) amarra o valor a banco, coleção, `_id` e campo: um valor copiado para outra pessoa ou outro campo não decifra.
- **Formato**: `enc:v1:<kid>:<base64url(nonce + cifrado + tag)>`. O `kid` são 8 hexadecimais do SHA-256 da chave com rótulo. Sem o prefixo
  `enc:` é legado em texto puro. Uma versão desconhecida nunca é lida como texto puro.
- **Chave**: `EMPIREMUSE_DATA_KEY`, base64 de 32 bytes aleatórios, lida só pelo `config_loader` e validada na subida (mal formada: o bot não
  sobe). `EMPIREMUSE_DATA_KEY_OLD`, opcional, serve só para decifrar durante uma troca de chave.
- **Sem chave**: o bot só sobe sem nenhum token guardado (instalação nova), com um ERROR; aí gravar um token levanta
  `DataKeyMissing`. Com qualquer token no banco (cifrado ou legado), ou sem resposta do banco, **não sobe**. Texto puro nunca mais vai ao
  banco.
- **Chave errada**: com a chave, a subida também **não sobe** se algum valor foi cifrado por uma chave que ela não tem (nem a atual, nem a
  `_OLD`, ou versão desconhecida), ou se uma amostra de até 5 documentos cifrados com uma chave conhecida não decifra. Sem resposta do banco,
  sobe com um aviso.
- **Nunca destruir o que não se lê**: um valor que este processo não decifra (ou qualquer token, sem chave) chega ao código como
  `UnreadableSecret`, uma `str` vazia que carrega o valor cru. Uma gravação sem relação com ele (`last_tracks`, prefixo) devolve o valor ao
  banco como estava. Só um token novo ou um `""` explícito (desligar, apagar dados) o substituem. O log traz o campo e o motivo, nunca o
  dado.
- **Migração**: ela é preguiçosa (todo documento regravado sai cifrado com a chave atual) e há uma passada única, idempotente, numa tarefa
  de fundo na subida, no banco em uso e também no TinyMongo local quando há Mongo (um `global.users` de antes do Mongo não fica em texto
  puro no disco). Essa passada cifra o legado e recifra o que a chave antiga cifrou, em lotes de 200 por ordem de `_id`, só com valores
  fora da chave atual, com pausa entre lotes e teto de 5.000 lotes por subida. Cada troca é condicional (só se o valor ainda é o lido),
  então nunca cria documento, nunca volta atrás de uma gravação feita no meio e nunca recria um documento apagado. O que não decifra fica
  como está. O log traz só contagens.
- **Texto puro depois da migração**: quando a passada termina sem teto em todos os bancos, o texto puro num campo de token deixa de valer
  (vale vazio e some na próxima gravação, com um aviso sem o valor). Antes disso ele ainda é legado legítimo. Motivo: quem só escreve no
  banco não consegue plantar um token que o bot passaria a usar e a cifrar como se fosse da pessoa.

## Modelo de ameaças

| Ameaça | Resposta |
|---|---|
| Vazamento do banco (dump, acesso de leitura) | Só valores cifrados; a chave fica no ambiente do processo, fora do banco. |
| Vazamento de backup | Igual: o backup do banco não leva a chave. Guarde a chave fora dos backups do banco. |
| Vazamento por log | Nenhum log traz token, valor cifrado ou chave; a chave também é mascarada pelo redator (nome com `KEY`). |
| Vazamento da chave | Troca: nova chave em `EMPIREMUSE_DATA_KEY` e a antiga em `EMPIREMUSE_DATA_KEY_OLD`; a migração recifra tudo e depois a antiga sai. |
| Adulteração ou troca de valores entre pessoas | A tag do GCM e o AAD falham: o valor vale vazio (e é preservado), nunca o de outra pessoa. |
| Chave errada configurada | A subida confere kids e uma amostra e não sobe; nada é sobrescrito. |
| Token plantado em texto puro | Depois da migração, texto puro vale vazio e é removido na próxima gravação. |
| Rebaixamento para texto puro | Sem chave, nada é gravado; com qualquer token no banco e sem chave, o bot não sobe. |

Fora do escopo: quem lê a memória ou o ambiente do processo (já tem a chave e o token do bot), e quem tem escrita no banco e apaga valores.

## Alternativas Consideradas

### Alternativa 1: Fernet
- **Prós**: API de alto nível, no mesmo pacote.
- **Contras**: AES-128-CBC com HMAC, sem dado associado (não amarra o valor ao documento) e sem identificador de chave no formato.
- **Por que não**: o pedido é chave de 256 bits, troca com `kid` e AAD.

### Alternativa 2: Hash em vez de cifra (para o token do RPC)
- **Prós**: nem a chave do processo recupera o valor.
- **Contras**: o bot mostra o token do RPC de novo à pessoa e precisa enviar a sessão do Last.fm e o refresh token aos serviços.
- **Por que não**: esses valores precisam voltar a ser texto puro.

### Alternativa 3: Cifra do banco inteiro (Mongo com cifra em repouso, disco cifrado)
- **Prós**: cobre todos os dados.
- **Contras**: não protege um dump lógico nem um backup exportado, e depende do provedor.
- **Por que não**: pode somar, mas não substitui a cifra na aplicação.

## Consequências

### Positivas
- Um banco ou backup vazado não entrega credenciais usáveis.
- Um ponto só (`utils/db.py` com `utils/secret_fields.py`) cobre todo leitor e gravador atual e futuro desses campos; o acesso cru da
  subida e da migração fica em `utils/secret_store.py`, um adaptador por backend.

### Negativas
- Dependência nova (`cryptography`; no macOS Intel fica na 48.0.1, a última versão com wheel lá).
- Perder a chave equivale a desligar todos os vínculos: cada pessoa liga de novo.
- Filtro de banco por valor exato desses campos deixa de funcionar (hoje não há nenhum).

### Riscos e Mitigações
- **Risco**: subir sem a chave depois de ter cifrado.
  - **Mitigação**: o bot não sobe, e o log diz qual variável configurar.
- **Risco**: a chave antiga fica configurada para sempre.
  - **Mitigação**: o log da migração conta o que foi recifrado; com zero ilegíveis e zero recifrados, apague `EMPIREMUSE_DATA_KEY_OLD`.
