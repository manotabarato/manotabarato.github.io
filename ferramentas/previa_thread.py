"""Monta uma thread da fila (threads.yaml) com as ofertas da reserva, conferidas agora,
e manda ao Buffer como RASCUNHO (não publica). Uso: python ferramentas/previa_thread.py t01"""
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bot

alvo = sys.argv[1]
h = bot.carregar_historico()
h.setdefault("postados", {})
agora = datetime.now(timezone.utc)
cands = [(r["dados"], r["chave"], r["loja"], r["dado"], r["msg"], r["quando"]) for r in h.get("reserva", [])]
cands.sort(key=lambda c: bot.nota(c[0], c[2], c[5], agora, h.get("recentes", []))[0], reverse=True)
item = next(i for i in bot.carregar_threads() if str(i["id"]) == alvo)
montada = bot.montar_thread(item, cands, agora)
if not montada:
    sys.exit("A thread não fechou com as ofertas de agora.")
posts, _ = montada
for n, (texto, foto) in enumerate(posts, 1):
    print(f"--- {n}/{len(posts)}", foto or "")
    print(texto)
canal = h.get("buffer_canal_x") or bot.achar_canal_x(h)
print("Rascunho no Buffer:", bot.enviar_thread(canal, posts, rascunho=True))
