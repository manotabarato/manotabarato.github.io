"""Teste temporário: monta a thread t00 com a reserva e manda ao Buffer como RASCUNHO."""
import sys
sys.path.insert(0, ".")
import bot
from datetime import datetime, timezone
h = bot.carregar_historico()
h.setdefault("postados", {})
agora = datetime.now(timezone.utc)
cands = [(r["dados"], r["chave"], r["loja"], r["dado"], r["msg"], r["quando"]) for r in h.get("reserva", [])]
cands.sort(key=lambda c: bot.nota(c[0], c[2], c[5], agora, h.get("recentes", []))[0], reverse=True)
item = next(i for i in bot.carregar_threads() if i["id"] == "t00")
montada = bot.montar_thread(item, cands, agora)
posts, _ = montada
for n, (t, f) in enumerate(posts, 1):
    print(f"--- {n}", f or "")
    print(t)
canal = h.get("buffer_canal_x") or bot.achar_canal_x(h)
print("RASCUNHO:", bot.enviar_thread(canal, posts, rascunho=True))
