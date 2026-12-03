# Bot Mano, Tá Barato

Garimpa ofertas da Amazon em canais públicos do Telegram, troca o link pela tag `manotabarato-20` e manda o post para o Buffer publicar no @manotabarato do X.

## Como funciona

A cada 30 minutos o GitHub roda o `bot.py`:

1. **Garimpo:** lê `t.me/s/<canal>` de cada canal do `config.yaml`.
2. **Filtro:** palavras bloqueadas, desconto mínimo, preço máximo e produto repetido.
3. **Troca do link:** segue o link curto até a Amazon, pega o código (ASIN) e monta o link com a nossa tag.
4. **Post:** texto no estilo "Mano, tá barato", com preço, cupom, link e `#publi`.
5. **Buffer:** em `modo: rascunho` o post vai para os rascunhos; em `modo: automatico` é publicado na hora.

## Arquivos

- `config.yaml`: canais, filtros, horários e textos. Edite pelo GitHub (ícone de lápis).
- `historico.json`: memória do bot (últimas mensagens lidas e produtos postados). Não precisa mexer.
- `.github/workflows/bot.yml`: o agendamento a cada 30 minutos.

## Segredo necessário

Em **Configurações → Segredos e variáveis → Ações**: `BUFFERAPIKEY` com a chave da API do Buffer.

## Rodar na hora

Aba **Ações** → **Bot Mano Ta Barato** → **Run workflow**.

## Testar no computador (sem postar)

```
pip install -r requirements.txt
python bot.py --teste
```
