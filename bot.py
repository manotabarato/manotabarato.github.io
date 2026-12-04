"""
Bot "Mano, Tá Barato"
Garimpa ofertas da Amazon em canais públicos do Telegram, troca o link pela
nossa tag de afiliado e envia o post para o Buffer publicar no X.

Roda a cada 20 minutos, acionado pelo cron-job.org (ver .github/workflows/bot.yml).
Configurações ficam em config.yaml. A memória fica em historico.json.
"""

import json
import os
import random
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests
import yaml
from bs4 import BeautifulSoup

PASTA = Path(__file__).parent
CONFIG = yaml.safe_load((PASTA / "config.yaml").read_text(encoding="utf-8"))
ARQ_HISTORICO = PASTA / "historico.json"

BUFFER_URL = "https://api.buffer.com"
BUFFER_KEY = os.environ.get("BUFFER_API_KEY", "").strip()

NAVEGADOR = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    ),
    "Accept-Language": "pt-BR,pt;q=0.9",
}

DOMINIOS_AMAZON = ("amazon.com.br", "amzn.to", "amzn.com", "a.co")
RE_ASIN = re.compile(r"/(?:dp|gp/product|gp/aw/d|exec/obidos/ASIN)/([A-Z0-9]{10})")
RE_PRECO = re.compile(r"R\$\s?(\d{1,3}(?:\.\d{3})*(?:,\d{2})?|\d+(?:,\d{2})?)")
RE_PORCENTO = re.compile(r"(\d{1,2})\s?%\s?(?:OFF|off|de desconto)")
RE_CUPOM = re.compile(r"cupo[mn]s?\s*[:\-]?\s*([A-Z0-9]{4,20})", re.IGNORECASE)
RE_EMOJI = re.compile(
    "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF‍️]+"
)


def log(msg):
    print(f"[{datetime.now(ZoneInfo('America/Sao_Paulo')):%H:%M:%S}] {msg}", flush=True)


# ---------------------------------------------------------------- memória

def carregar_historico():
    if ARQ_HISTORICO.exists():
        return json.loads(ARQ_HISTORICO.read_text(encoding="utf-8"))
    return {}


def salvar_historico(h):
    # guarda só os produtos dos últimos 7 dias para o arquivo não crescer
    limite = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    h["postados"] = {k: v for k, v in h.get("postados", {}).items() if v > limite}
    ARQ_HISTORICO.write_text(json.dumps(h, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------------------------------------------------------- etapa 1: garimpo

def ler_canal(canal):
    """Lê a página pública t.me/s/<canal> e devolve as mensagens."""
    url = f"https://t.me/s/{canal}"
    r = requests.get(url, headers=NAVEGADOR, timeout=20)
    r.raise_for_status()
    sopa = BeautifulSoup(r.text, "html.parser")
    mensagens = []
    for bloco in sopa.select("div.tgme_widget_message[data-post]"):
        try:
            msg_id = int(bloco["data-post"].split("/")[-1])
        except ValueError:
            continue
        caixa_texto = bloco.select_one("div.tgme_widget_message_text")
        if not caixa_texto:
            continue
        texto = caixa_texto.get_text("\n", strip=True)
        links = [a["href"] for a in caixa_texto.select("a[href]") if a["href"].startswith("http")]
        links += re.findall(r"https?://\S+", texto)
        foto = None
        moldura = bloco.select_one("a.tgme_widget_message_photo_wrap")
        if moldura and "background-image" in moldura.get("style", ""):
            achado = re.search(r"url\('([^']+)'\)", moldura["style"])
            if achado:
                foto = achado.group(1)
        mensagens.append({
            "id": msg_id,
            "canal": canal,
            "texto": texto,
            "links": list(dict.fromkeys(links)),
            "foto": foto,
        })
    return sorted(mensagens, key=lambda m: m["id"])


# ---------------------------------------------------------------- etapa 2: filtro

def numero(preco_txt):
    return float(preco_txt.replace(".", "").replace(",", "."))


def extrair_dados(texto):
    linhas = [RE_EMOJI.sub("", l).strip(" -•*:|⁠") for l in texto.splitlines()]
    linhas = [l for l in linhas if l and not l.lower().startswith("http")]
    nome = ""
    # canais como o Pechinchou marcam o nome do produto com "•"
    for bruta in texto.splitlines():
        if bruta.strip().startswith("•"):
            candidato = RE_EMOJI.sub("", bruta).strip(" -•*:|⁠")
            if len(candidato) >= 8:
                nome = candidato
                break
    for l in ([] if nome else linhas[:8]):
        letras = [c for c in l if c.isalpha()]
        so_maiusculas = letras and sum(c.isupper() for c in letras) / len(letras) > 0.8
        ruim = any(p in l.lower() for p in ("r$", "%", "http", "cupom", "frete", "achado", "aproveite"))
        if len(letras) >= 8 and not so_maiusculas and not ruim:
            nome = l
            break
    if not nome and linhas:
        nome = linhas[0]

    # tira parcelas ("10x de R$ 19,90") e valores de cupom ("R$ 20 OFF"),
    # que não são o preço do produto
    so_precos = re.sub(r"\d{1,2}\s?x\s?(?:de\s)?R\$\s?[\d.,]+", " ", texto, flags=re.IGNORECASE)
    so_precos = re.sub(r"R\$\s?[\d.,]+\s?(?:OFF|de desconto|de cashback)", " ", so_precos, flags=re.IGNORECASE)
    precos = [numero(p) for p in RE_PRECO.findall(so_precos)]
    preco_de = preco_por = None
    if len(precos) >= 2:
        preco_de, preco_por = max(precos[:3]), min(precos[:3])
        if preco_de == preco_por:
            preco_de = None
    elif precos:
        preco_por = precos[0]

    # o desconto é sempre calculado pelos preços que vão no post, para nunca
    # mostrar um "% OFF" que não bate com o "de/por"
    # sem preço "de", não mostramos % (o canal costuma escrever "até 49% OFF"
    # da campanha, e não do produto)
    desconto = None
    if preco_de and preco_por:
        desconto = round((1 - preco_por / preco_de) * 100)
    if desconto is not None and desconto <= 0:
        desconto = None

    cupom = None
    achado = RE_CUPOM.search(texto)
    if achado:
        codigo = achado.group(1)
        if any(ch.isdigit() for ch in codigo) or codigo.isupper():
            cupom = codigo

    return {"nome": nome, "preco_de": preco_de, "preco_por": preco_por,
            "desconto": desconto, "cupom": cupom}


def passa_no_filtro(dados, texto):
    f = CONFIG["filtro"]
    minusculo = texto.lower()
    if any(p.lower() in minusculo for p in f.get("palavras_bloqueadas", [])):
        return False, "palavra bloqueada"
    obrigatorias = f.get("palavras_obrigatorias") or []
    if obrigatorias and not any(p.lower() in minusculo for p in obrigatorias):
        return False, "fora do nicho"
    if not dados["preco_por"]:
        return False, "sem preço"
    if dados["desconto"] is None:
        if not f.get("aceitar_sem_desconto", False):
            return False, "sem desconto informado"
    elif dados["desconto"] < f["desconto_minimo"]:
        return False, f"desconto {dados['desconto']}% abaixo do mínimo"
    elif dados["desconto"] > f.get("desconto_maximo", 80):
        return False, f"desconto {dados['desconto']}% bom demais, provável erro de leitura"
    if len(dados["nome"]) < 15 or len(dados["nome"].split()) < 3:
        return False, f"nome curto demais ({dados['nome']!r})"
    genericos = ("custo-benefício", "custo benefício", "imperdível", "corre", "olha isso",
                 "promoção", "oferta", "achado", "preço baixo", "menor preço")
    if any(dados["nome"].lower().startswith(g) for g in genericos):
        return False, f"nome parece chamada, não produto ({dados['nome']!r})"
    if dados["preco_por"] > f.get("preco_maximo", 10**9):
        return False, "preço acima do máximo"
    return True, "ok"


# ---------------------------------------------------------------- etapa 3: troca do link

def dominio(url):
    host = urlparse(url).netloc.lower()
    return host[4:] if host.startswith("www.") else host


def achar_asin(url):
    achado = RE_ASIN.search(url)
    return achado.group(1) if achado else None


def resolver_link(url):
    """Segue os redirecionamentos e devolve o código do produto (ASIN) da Amazon."""
    if dominio(url).endswith("amazon.com.br"):
        asin = achar_asin(url)
        if asin:
            return asin
    try:
        r = requests.get(url, headers=NAVEGADOR, timeout=15, allow_redirects=True)
        caminho = [h.url for h in r.history] + [r.url]
        if "location" in {k.lower() for k in r.headers}:
            caminho.append(r.headers.get("Location", ""))
        corpo = r.text[:200000].replace("\\/", "/") if "html" in r.headers.get("Content-Type", "") else ""
    except requests.RequestException as e:
        log(f"    link {url}: erro ao abrir ({e})")
        return None
    for etapa in caminho:
        if dominio(etapa).endswith("amazon.com.br"):
            asin = achar_asin(etapa)
            if asin:
                return asin
    # encurtadores que redirecionam por JavaScript ou meta refresh:
    # procura o link da Amazon dentro da própria página
    achado = re.search(r"https?://(?:www\.)?amazon\.com\.br/[^\s\"'<>]*", corpo)
    if achado and achar_asin(achado.group(0)):
        return achar_asin(achado.group(0))
    curto = re.search(r"https?://(?:amzn\.to|a\.co)/[^\s\"'<>]+", corpo)
    if curto and curto.group(0) != url:
        return resolver_link(curto.group(0))
    log(f"    link {url}: terminou em {r.url} (status {r.status_code})")
    return None


def link_afiliado(asin):
    return f"https://www.amazon.com.br/dp/{asin}?tag={CONFIG['amazon_tag']}"


def asin_da_mensagem(msg):
    for url in msg["links"][:4]:
        d = dominio(url)
        ignorar = ("t.me", "telegram.org", "instagram.com", "shopee.com.br",
                   "aliexpress.com", "mercadolivre.com", "magazineluiza", "whatsapp.com")
        if any(i in d for i in ignorar):
            continue
        asin = resolver_link(url)
        if asin:
            return asin
    return None


# ---------------------------------------------------------------- etapa 4: criação do post

def brl(valor):
    inteiro = f"{valor:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return inteiro[:-3] if inteiro.endswith(",00") else inteiro


def montar_post(dados, link):
    p = CONFIG["post"]
    abertura = random.choice(p["aberturas"])
    emoji = random.choice(p["emojis"])
    hashtags = p["hashtags"][:]
    random.shuffle(hashtags)
    hashtags = ["#publi"] + hashtags[: p.get("quantidade_hashtags", 2)]

    if dados["preco_de"]:
        linha_preco = f"De R$ {brl(dados['preco_de'])} → R$ {brl(dados['preco_por'])}"
    else:
        linha_preco = f"Por R$ {brl(dados['preco_por'])}"
    if dados["desconto"]:
        linha_preco += f" ({dados['desconto']}% OFF)"

    partes_fim = []
    if dados["cupom"]:
        partes_fim.append(f"🎟 Cupom: {dados['cupom']}")
    partes_fim.append(f"👉 {link}")
    partes_fim.append(" ".join(hashtags))

    # o X conta qualquer link como 23 caracteres
    def tamanho(nome):
        texto = "\n".join([f"{abertura} {emoji}", "", nome, linha_preco, ""] + partes_fim)
        return len(texto) - len(link) + 23

    nome = dados["nome"]
    while tamanho(nome) > 280 and len(nome) > 20:
        nome = nome[: len(nome) - 5].rstrip() + "…"

    return "\n".join([f"{abertura} {emoji}", "", nome, linha_preco, ""] + partes_fim)


# ---------------------------------------------------------------- etapa 5: Buffer

def buffer(query, variaveis=None):
    r = requests.post(
        BUFFER_URL,
        headers={"Authorization": f"Bearer {BUFFER_KEY}", "Content-Type": "application/json"},
        json={"query": query, "variables": variaveis or {}},
        timeout=30,
    )
    r.raise_for_status()
    resposta = r.json()
    if resposta.get("errors"):
        raise RuntimeError(f"Buffer respondeu com erro: {resposta['errors']}")
    return resposta["data"]


def achar_canal_x(historico):
    if historico.get("buffer_canal_x"):
        return historico["buffer_canal_x"]
    orgs = buffer("query { account { organizations { id name } } }")["account"]["organizations"]
    for org in orgs:
        canais = buffer(
            "query { channels(input: {organizationId: %s}) { id name service } }"
            % json.dumps(org["id"])
        )["channels"]
        for c in canais:
            if c["service"].lower() in ("twitter", "x"):
                log(f"Canal do X no Buffer: {c['name']} ({c['id']})")
                historico["buffer_canal_x"] = c["id"]
                return c["id"]
    raise RuntimeError("Nenhum perfil do X conectado no Buffer.")


def enviar_buffer(canal_id, texto, foto):
    modo = CONFIG["publicacao"]["modo"]  # "rascunho" ou "automatico"
    campos = [
        f"channelId: {json.dumps(canal_id)}",
        f"text: {json.dumps(texto, ensure_ascii=False)}",
        "schedulingType: automatic",
        "mode: shareNow" if modo == "automatico" else "mode: addToQueue",
    ]
    if modo != "automatico":
        campos.append("saveToDraft: true")
    if foto and CONFIG["post"].get("usar_foto", True):
        campos.append(f"assets: [{{ image: {{ url: {json.dumps(foto)} }} }}]")
    mutacao = (
        "mutation { createPost(input: { " + ", ".join(campos) + " }) { "
        "... on PostActionSuccess { post { id } } "
        "... on MutationError { message } } }"
    )
    resultado = buffer(mutacao)["createPost"]
    if resultado.get("message"):
        raise RuntimeError(f"Buffer recusou o post: {resultado['message']}")
    return resultado["post"]["id"]


# ---------------------------------------------------------------- rodada

def dentro_do_horario():
    h = CONFIG["publicacao"]
    agora = datetime.now(ZoneInfo("America/Sao_Paulo")).hour
    return h["hora_inicio"] <= agora < h["hora_fim"]


def rodada(teste=False):
    historico = carregar_historico()
    historico.setdefault("ultimo_id", {})
    historico.setdefault("postados", {})
    agora = datetime.now(timezone.utc)
    janela = (agora - timedelta(hours=CONFIG["filtro"]["horas_sem_repetir"])).isoformat()

    if not teste and not dentro_do_horario():
        log("Fora do horário de postagem. Nada a fazer.")
        return

    candidatas = []
    for canal in CONFIG["canais"]:
        try:
            mensagens = ler_canal(canal)
        except Exception as e:  # um canal fora do ar não derruba a rodada
            log(f"Canal {canal}: erro ao ler ({e})")
            continue
        ultimo = historico["ultimo_id"].get(canal)
        if ultimo is None:
            # primeira vez: olha só as 5 mais recentes para não inundar
            novas = mensagens[-5:]
        else:
            novas = [m for m in mensagens if m["id"] > ultimo]
        if mensagens:
            historico["ultimo_id"][canal] = mensagens[-1]["id"]
        log(f"Canal {canal}: {len(novas)} mensagem(ns) nova(s)")

        for msg in novas:
            dados = extrair_dados(msg["texto"])
            ok, motivo = passa_no_filtro(dados, msg["texto"])
            if not ok:
                log(f"  #{msg['id']} descartada: {motivo}")
                continue
            asin = asin_da_mensagem(msg)
            if not asin:
                log(f"  #{msg['id']} descartada: não é da Amazon")
                continue
            if historico["postados"].get(asin, "") > janela:
                log(f"  #{msg['id']} descartada: {asin} já postado")
                continue
            candidatas.append((dados, asin, msg))

    candidatas.sort(key=lambda c: c[0]["desconto"] or 0, reverse=True)
    escolhidas = candidatas[: CONFIG["publicacao"]["posts_por_rodada"]]
    log(f"{len(candidatas)} oferta(s) aprovada(s), enviando {len(escolhidas)}")

    canal_x = None if teste else achar_canal_x(historico)
    for dados, asin, msg in escolhidas:
        texto = montar_post(dados, link_afiliado(asin))
        if teste:
            print("-" * 40)
            print(texto)
            print(f"[foto: {msg['foto']}]")
            continue
        try:
            post_id = enviar_buffer(canal_x, texto, msg["foto"])
            historico["postados"][asin] = agora.isoformat()
            log(f"  Enviado ao Buffer: {asin} (post {post_id})")
            time.sleep(3)
        except Exception as e:
            log(f"  Falha ao enviar {asin}: {e}")

    if not teste:
        salvar_historico(historico)


if __name__ == "__main__":
    modo_teste = "--teste" in sys.argv
    if not modo_teste and not BUFFER_KEY:
        sys.exit("Falta o segredo BUFFER_API_KEY.")
    rodada(teste=modo_teste)
