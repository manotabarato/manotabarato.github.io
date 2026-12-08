"""
Bot "Mano, Tá Barato"
Garimpa ofertas da Amazon em canais públicos do Telegram, troca o link pela
nossa tag de afiliado e envia o post para o Buffer publicar no X.

Roda a cada 20 minutos, acionado pelo cron-job.org (ver .github/workflows/bot.yml).
Versão 7.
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
    "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\u200d\ufe0f]+"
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
    linhas = [RE_EMOJI.sub("", l).strip(" -•*:|\u2060") for l in texto.splitlines()]
    linhas = [l for l in linhas if l and not l.lower().startswith("http")]
    nome = ""
    # canais como o Pechinchou marcam o nome do produto com "•"
    for bruta in texto.splitlines():
        if bruta.strip().startswith("•"):
            candidato = RE_EMOJI.sub("", bruta).strip(" -•*:|\u2060")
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

    # frase de destaque do próprio canal (ex.: Achados do TB usa "✨ ...")
    descricao = None
    for bruta in texto.splitlines():
        b = bruta.strip()
        if b.startswith("✨"):
            limpa = RE_EMOJI.sub("", b).strip(" -•*:|")
            if 15 <= len(limpa) <= 90 and "R$" not in limpa:
                descricao = limpa.rstrip(".") + "."
                break

    return {"nome": nome, "preco_de": preco_de, "preco_por": preco_por,
            "desconto": desconto, "cupom": cupom, "descricao": descricao}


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
                 "promoção", "oferta", "achado", "preço baixo", "menor preço",
                 "bateria de", "resposta tátil", "ideal para", "perfeito para", "conforto",
                 "design", "tecnologia", "qualidade", "som ", "tela ")
    if any(dados["nome"].lower().startswith(g) for g in genericos):
        return False, f"nome parece chamada, não produto ({dados['nome']!r})"
    letras = [c for c in dados["nome"] if c.isalpha()]
    if letras and sum(c.isupper() for c in letras) / len(letras) > 0.7:
        return False, f"nome todo em maiúsculas, costuma ser chamada ({dados['nome']!r})"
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


# frase curta por tipo de produto, no tom "Mano, tá barato"
COPIES = [
    (("smart tv", " tv ", "televisão", "televisor"),
     ["Ideal pra maratonar série no quarto sem gastar muito.",
      "Tela nova pra ver o jogo com a rapaziada."]),
    (("fone", "headphone", "earbud", "caixa de som", "soundbar", "jbl", "airpods"),
     ["Som brabo pra treino, busão e rolê.",
      "Pra curtir o som no talo sem pagar caro."]),
    (("ps5", "playstation", "xbox", "nintendo", "switch", "jogo ", "game"),
     ["Pra jogar a noite toda sem pesar no bolso.",
      "O game que faltava, por um preço honesto."]),
    (("teclado", "mouse", "headset", "monitor", "gamer", "cadeira gamer", "webcam"),
     ["Pra deixar o setup no padrão sem quebrar a conta.",
      "Upgrade no setup com preço de quebrada."]),
    (("smartphone", "celular", "iphone", "galaxy", "xiaomi", "redmi", "motorola", "moto g"),
     ["Celular novo sem pagar preço de loja.",
      "Hora de aposentar o celular de tela trincada."]),
    (("notebook", "ssd", "memória ram", "processador", "placa de vídeo", "rtx", "ryzen", "tablet", "ipad"),
     ["Pra trabalhar, estudar ou jogar sem travar.",
      "Upgrade de respeito com desconto de verdade."]),
    (("tênis", "tenis", "camisa", "camiseta", "bermuda", "boné", "jaqueta", "moletom", "relógio", "mochila"),
     ["Pra andar no estilo gastando pouco.",
      "Visual na régua sem estourar o cartão."]),
    (("whisky", "gin", "vodka", "cerveja", "vinho", "licor", "cachaça", "energético"),
     ["Pro fim de semana com a rapaziada. Beba com moderação.",
      "Abastece o rolê pagando menos. Beba com moderação."]),
    (("furadeira", "parafusadeira", "ferramenta", "jogo de chaves", "bosch", "makita", "dewalt", "black+decker"),
     ["Ferramenta boa pra resolver os corre de casa.",
      "Pra parar de pedir emprestado pro vizinho."]),
    (("pneu", "automotivo", "carro", "moto", "capacete", "aspirador automotivo"),
     ["Pra deixar a nave no grau.",
      "Cuidado com a máquina gastando pouco."]),
    (("whey", "creatina", "suplemento", "pré-treino", "pre treino", "proteína"),
     ["Pra manter o shape sem gastar o salário.",
      "Treino em dia, bolso também."]),
    (("perfume", "barbeador", "oneblade", "aparador", "barba", "desodorante"),
     ["Pra ficar no trato gastando pouco.",
      "Cheiroso e no grau, pagando menos."]),
    (("air fryer", "fritadeira", "cafeteira", "liquidificador", "micro-ondas", "geladeira", "panela"),
     ["Facilita a vida na cozinha pagando pouco.",
      "Cozinha equipada sem gastar muito."]),
]


def escolher_copy(dados):
    """Frase curta sobre o produto: primeiro a do próprio canal (linha com ✨),
    senão uma frase pronta pelo tipo de produto."""
    if dados.get("descricao"):
        return dados["descricao"]
    nome = f" {dados['nome'].lower()} "
    for palavras, frases in COPIES:
        if any(p in nome for p in palavras):
            return random.choice(frases)
    return None


def montar_post(dados, link):
    p = CONFIG["post"]
    abertura = random.choice(p["aberturas"])
    emoji = random.choice(p["emojis"])
    hashtags = p["hashtags"][:]
    random.shuffle(hashtags)
    hashtags = ["#publi"] + hashtags[: p.get("quantidade_hashtags", 2)]

    if dados["preco_de"]:
        linha_preco = f"💰 De R$ {brl(dados['preco_de'])} por R$ {brl(dados['preco_por'])}"
    else:
        linha_preco = f"💰 Por R$ {brl(dados['preco_por'])}"
    if dados["desconto"]:
        linha_preco += f" ({dados['desconto']}% OFF)"

    copy = escolher_copy(dados) if p.get("usar_copy", True) else None

    fim = []
    if dados["cupom"]:
        fim.append(f"🎟 Cupom: {dados['cupom']}")
    fim.append(f"👉 {link}")
    fim.append(" ".join(hashtags))

    def montar(nome, copy):
        linhas = [f"{abertura} {emoji}", "", nome]
        if copy:
            linhas += ["", f"🔥 {copy}"]
        linhas += ["", linha_preco, ""] + fim
        return "\n".join(linhas)

    # o X conta qualquer link como 23 caracteres
    def tamanho(texto):
        return len(texto) - len(link) + 23

    nome = dados["nome"]
    if copy and tamanho(montar(nome, copy)) > 280:
        copy = None
    while tamanho(montar(nome, copy)) > 280 and len(nome) > 20:
        nome = nome[: len(nome) - 5].rstrip() + "…"
    return montar(nome, copy)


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
