"""
Bot "Mano, Tá Barato"
Garimpa ofertas da Amazon em canais públicos do Telegram, troca o link pela
nossa tag de afiliado e envia o post para o Buffer publicar no X.

Roda a cada 20 minutos, acionado pelo cron-job.org (ver .github/workflows/bot.yml).
Versão 11 (Amazon + Shopee com ou sem API + Mercado Livre + frase por IA + leitura de preço linha a linha).
Configurações ficam em config.yaml. A memória fica em historico.json.
"""

import hashlib
import html
import json
import os
import random
import re
import unicodedata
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

SHOPEE_URL = "https://open-api.affiliate.shopee.com.br/graphql"
SHOPEE_APP_ID = os.environ.get("SHOPEE_APP_ID", "").strip()
SHOPEE_SECRET = os.environ.get("SHOPEE_SECRET", "").strip()

GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
# conversa privada que recebe os avisos (segredo: o repositório é público)
TELEGRAM_AVISO_CHAT = os.environ.get("TELEGRAM_AVISO_CHAT", "").strip()
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{}:generateContent"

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
RE_CUPOM = re.compile(r"(?:cupo[mn]s?|c[óo]digo)\s*[:\-]?\s*([A-Z0-9]{4,20})", re.IGNORECASE)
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
    h["telegram_postados"] = {k: v for k, v in h.get("telegram_postados", {}).items() if v > limite}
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
        # preço riscado (<s>) é o preço "de": marca para não confundir
        for riscado in caixa_texto.select("s, del, strike"):
            conteudo = riscado.get_text(" ", strip=True)
            if "R$" in conteudo and not conteudo.lower().startswith("de"):
                riscado.string = "De " + conteudo
        texto = caixa_texto.get_text("\n", strip=True)
        # alguns canais escondem caracteres invisíveis no meio das palavras
        texto = re.sub("[⁠​­﻿]", "", texto)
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


# linhas com estas palavras falam de preço, mas não são o preço do produto
# ("Custa quase R$30", "saindo a R$20 cada", "saiu de R$179 para R$190", "10x de R$19")
RUIDO_PRECO = ("cada", "quase", "saindo", "partir de", "até r$", "menos de", "mais de",
               "acima de", "abaixo de", "já foi", "histórico", "historico", "menor preço",
               "média", "frete", "compre", "leve ", "unidade", "cashback", " off",
               "economize", "economia", "parcela", "sem juros", "x de r$", "x r$",
               "saiu de", "subiu", "caiu", "custava", "custa", "por mês", "/mês",
               "assinatura", "prime", "desconto de", "de desconto", "cupom de r$")
RE_PARCELA = re.compile(r"\d{1,2}\s?x\s?(?:de\s)?R\$", re.IGNORECASE)
RE_DE_POR = re.compile(r"\bde:?\s*R\$\s?([\d.,]+)[^\n]*?\b(?:por|→|->|para):?\s*R\$\s?([\d.,]+)",
                       re.IGNORECASE)


def ler_precos(texto):
    """Acha o preço "de" e o preço "por" olhando linha por linha.
    Só aceita como "de" um preço riscado ou escrito "De R$"; o "por" é o primeiro
    preço "limpo" (linha de preço, sem conversa em volta). Na dúvida, fica sem o "de"."""
    brutas = texto.splitlines()
    # no Pechinchou a manchete vem antes da linha "•" e costuma ter preço de conversa
    inicio = 0
    for i, b in enumerate(brutas):
        if b.strip().startswith("•"):
            inicio = i + 1
            break
    preco_de = preco_por = None
    for bruta in brutas[inicio:]:
        linha = RE_EMOJI.sub("", bruta).strip(" -•*:|\u2060")
        baixo = linha.lower()
        if "R$" not in linha or RE_PARCELA.search(linha):
            continue
        junto = RE_DE_POR.search(linha)
        if junto and not any(r in baixo for r in RUIDO_PRECO):
            return numero(junto.group(1)), numero(junto.group(2))
        valores = [numero(v) for v in RE_PRECO.findall(linha)]
        if not valores:
            continue
        if re.match(r"^(de|era|antes)\b", baixo):
            resto = re.sub(r"^(de|era|antes)\b", "", baixo)
            if preco_de is None and not any(r in resto for r in RUIDO_PRECO):
                preco_de = valores[0]
                if len(valores) >= 2 and preco_por is None:
                    preco_por = valores[1]
            continue
        if any(r in baixo for r in RUIDO_PRECO):
            continue
        if preco_por is None:
            preco_por = valores[0]
    if preco_de is not None and preco_por is not None and preco_de <= preco_por:
        preco_de = None
    if preco_por is None:
        preco_de = None
    return preco_de, preco_por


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
        # chamada antes do nome (ex.: "5 Bocas com Tampo de Vidro!")
        ruim = ruim or (l.endswith("!") and len(l) < 70 and len(linhas) > 1)
        if len(letras) >= 8 and not so_maiusculas and not ruim:
            nome = l
            break
    if not nome and linhas:
        nome = linhas[0]

    preco_de, preco_por = ler_precos(texto)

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


def passa_no_filtro(dados, texto, liberadas=()):
    """liberadas: palavras bloqueadas que o site aceita (o X e o Telegram continuam sem elas)."""
    f = CONFIG["filtro"]
    minusculo = texto.lower()
    livres = {p.lower() for p in liberadas}
    if any(p.lower() in minusculo for p in f.get("palavras_bloqueadas", []) if p.lower() not in livres):
        return False, "palavra bloqueada"
    obrigatorias = f.get("palavras_obrigatorias") or []
    if obrigatorias and not any(p.lower() in minusculo for p in obrigatorias):
        return False, "fora do nicho"
    if not dados["preco_por"]:
        return False, "sem preço"
    if re.search(r"(comprando|na compra de|compre|leve)\s+\d+\s*(unidades|un\b|itens|peças)?", minusculo):
        return False, "preço só vale comprando várias unidades"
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
                 "design", "tecnologia", "qualidade", "som ", "tela ", "preço", "desconto",
                 "economia", "barato", "super ", "mega ", "kit com tudo",
                 "inclui", "modos de", "modo ", "com ", "para ", "pra ", "remove",
                 "garante", "possui", "conta com", "acompanha", "compatível", "funciona")
    if any(dados["nome"].lower().startswith(g) for g in genericos):
        return False, f"nome parece chamada, não produto ({dados['nome']!r})"
    if any(t in dados["nome"].lower() for t in ("a partir de", "a partir do", "até ")):
        return False, f"nome é chamada de campanha ({dados['nome']!r})"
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
    # só confia se a página tiver um único produto da Amazon (página com vários
    # produtos já fez o bot postar produto errado, caso do Pechinchou)
    asins = {achar_asin(a) for a in re.findall(r"https?://(?:www\.)?amazon\.com\.br/[^\s\"'<>]*", corpo)}
    asins.discard(None)
    if len(asins) == 1:
        return asins.pop()
    if len(asins) > 1:
        log(f"    link {url}: página com {len(asins)} produtos da Amazon, não dá para saber qual")
        return None
    curto = re.search(r"https?://(?:amzn\.to|a\.co)/[^\s\"'<>]+", corpo)
    if curto and curto.group(0) != url:
        return resolver_link(curto.group(0))
    log(f"    link {url}: terminou em {r.url} (status {r.status_code})")
    return None


def link_afiliado(asin, canal=None):
    # tag por canal (x, tg, site...) para saber de onde veio a venda; sem tag do canal usa a geral
    tag = (CONFIG.get("amazon_tags") or {}).get(canal) or CONFIG["amazon_tag"]
    return f"https://www.amazon.com.br/dp/{asin}?tag={tag}"


# ---- Shopee

RE_SHOPEE_ITEM = [
    re.compile(r"shopee\.com\.br/product/(\d+)/(\d+)"),
    re.compile(r"-i\.(\d+)\.(\d+)"),
    re.compile(r"shopee\.com\.br/[^/?#]+/(\d+)/(\d+)"),
]


def shopee_api_ligada():
    return bool(SHOPEE_APP_ID and SHOPEE_SECRET)


def shopee_id_afiliado():
    return str(CONFIG.get("shopee_afiliado_id") or "").strip()


def shopee_ligada():
    """Liga com a Open API (segredos) ou, sem ela, só com o ID de afiliado do config."""
    if not CONFIG.get("lojas", {}).get("shopee", False):
        return False
    return shopee_api_ligada() or bool(shopee_id_afiliado())


def achar_item_shopee(url):
    from urllib.parse import unquote
    url = unquote(unquote(url))
    for regex in RE_SHOPEE_ITEM:
        achado = regex.search(url)
        if achado:
            return achado.group(1), achado.group(2)
    return None


def resolver_shopee(url):
    """Segue o link curto da Shopee até o produto e devolve (loja, item)."""
    item = achar_item_shopee(url)
    if item:
        return item
    try:
        r = requests.get(url, headers=NAVEGADOR, timeout=15, allow_redirects=True)
    except requests.RequestException as e:
        log(f"    link {url}: erro ao abrir ({e})")
        return None
    for etapa in [h.url for h in r.history] + [r.url, r.headers.get("Location", "")]:
        item = achar_item_shopee(etapa or "")
        if item:
            return item
    corpo = r.text[:200000] if "html" in r.headers.get("Content-Type", "") else ""
    item = achar_item_shopee(corpo)
    if item:
        return item
    log(f"    link {url}: não achei o produto da Shopee (terminou em {r.url}, status {r.status_code})")
    return None


def shopee_api(query):
    corpo = json.dumps({"query": query}, separators=(",", ":"))
    ts = str(int(time.time()))
    assinatura = hashlib.sha256((SHOPEE_APP_ID + ts + corpo + SHOPEE_SECRET).encode()).hexdigest()
    r = requests.post(
        SHOPEE_URL,
        data=corpo,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"SHA256 Credential={SHOPEE_APP_ID}, Timestamp={ts}, Signature={assinatura}",
        },
        timeout=20,
    )
    r.raise_for_status()
    resposta = r.json()
    if resposta.get("errors"):
        raise RuntimeError(f"Shopee respondeu com erro: {resposta['errors']}")
    return resposta["data"]


def link_shopee_sem_api(produto):
    """Link de afiliado montado à mão (formato "an_redir" do portal de afiliados)."""
    from urllib.parse import quote
    return (
        "https://s.shopee.com.br/an_redir?origin_link=" + quote(produto, safe="")
        + f"&affiliate_id={shopee_id_afiliado()}&sub_id=manotabarato"
    )


def link_shopee(loja, item):
    produto = f"https://shopee.com.br/product/{loja}/{item}"
    if not shopee_api_ligada():
        return link_shopee_sem_api(produto)
    query = (
        'mutation { generateShortLink(input: { originUrl: %s, subIds: ["manotabarato"] }) '
        "{ shortLink } }" % json.dumps(produto)
    )
    try:
        return shopee_api(query)["generateShortLink"]["shortLink"]
    except Exception as e:
        if not shopee_id_afiliado():
            raise
        log(f"    API da Shopee falhou ({e}); usando o link montado com o ID de afiliado")
        return link_shopee_sem_api(produto)


# ---- Mercado Livre (sem API: link do produto + parâmetros de afiliado)

# produto de catálogo (/p/MLB123) ou anúncio de vendedor (/up/MLBU123)
RE_ML_PRODUTO = re.compile(r"mercadolivre\.com\.br/([^/?#\s\"']+)/u?p/(MLBU?\d+)")
# anúncio avulso: produto.mercadolivre.com.br/MLB-4176446999-relogio-luxo-..._JM
RE_ML_ANUNCIO = re.compile(r"produto\.mercadolivre\.com\.br/(MLB-\d+)-([a-z0-9-]+?)-?_JM")


def ml_do_link(texto):
    """(slug, id) do produto num link do Mercado Livre, em qualquer dos 3 formatos."""
    achado = RE_ML_PRODUTO.search(texto)
    if achado:
        return achado.group(1), achado.group(2)
    achado = RE_ML_ANUNCIO.search(texto)
    if achado:
        return achado.group(2), achado.group(1)
    return None


def ml_ligado():
    return CONFIG.get("lojas", {}).get("mercadolivre", False) and bool(
        str(CONFIG.get("ml_afiliado", {}).get("matt_tool") or "").strip())


def palavras(texto):
    texto = unicodedata.normalize("NFKD", texto.lower())
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    return {w for w in re.findall(r"[a-z0-9]+", texto) if len(w) >= 3}


def numeros(texto):
    texto = unicodedata.normalize("NFKD", texto.lower())
    return set(re.findall(r"[a-z0-9]*\d[a-z0-9]*", texto))


GENERICAS = {
    "com", "para", "sem", "por", "das", "dos", "kit", "cor", "cores", "sabor", "original", "premium",
    "novo", "nova", "unidade", "unidades", "pote", "refil", "pacote", "caixa", "tamanho",
    "whey", "protein", "proteina", "concentrado", "isolado", "creatina", "monohidratada", "suplemento",
    "baunilha", "chocolate", "morango", "branco", "branca", "preto", "preta", "azul", "rosa", "cinza",
    "vermelho", "verde", "masculino", "feminino", "unissex", "adulto", "infantil",
}


def nomes_batem(pagina, oferta):
    """Confere se a página é do mesmo produto da oferta: metade das palavras em comum
    e todos os números da oferta (tamanho, quantidade, modelo) presentes na página."""
    oferta = re.sub(r"\([^)]*\)", " ", oferta)  # "(2 cores)" e afins não contam
    pa, pb = palavras(pagina), palavras(oferta)
    if not pa or not pb:
        return False
    if not numeros(oferta) <= numeros(pagina):
        return False
    if len(pa & pb) / min(len(pa), len(pb)) < 0.5:
        return False
    # marca/modelo: as palavras que distinguem o produto (tira tipo, sabor, cor e números)
    # "Whey Fort Vitafor" x "Whey Bold": batem whey/baunilha/900g, mas fort/vitafor não
    pa_d = {w for w in pa - GENERICAS if not any(c.isdigit() for c in w)}
    pb_d = {w for w in pb - GENERICAS if not any(c.isdigit() for c in w)}
    if not pb_d:
        return True
    return len(pa_d & pb_d) / len(pb_d) >= 0.5


def resolver_ml(url, nome):
    """Devolve (slug, MLB) do produto. Links meli.la caem na página "social" de outro
    afiliado; ali o produto em destaque é o 1º card, e só aceitamos se o nome bater
    com o da oferta (página de lista/cupom mostra produto aleatório)."""
    from urllib.parse import unquote
    achado = ml_do_link(unquote(url))
    if achado:
        return achado
    try:
        r = requests.get(url, headers=NAVEGADOR, timeout=20, allow_redirects=True)
    except requests.RequestException as e:
        log(f"    link {url}: erro ao abrir ({e})")
        return None
    achado = ml_do_link(unquote(r.url))
    if achado:
        return achado
    if "/social/" not in r.url:
        log(f"    link {url}: Mercado Livre sem produto (terminou em {r.url[:120]})")
        return None
    corpo = r.text.replace("\\u002F", "/")
    # só o 1º card: a 1ª "url" depois de "polycards" (antes, um card com link /up/
    # fazia a busca pular para o próximo card, que era outro produto)
    inicio = corpo.find('"polycards":[')
    primeira = re.search(r'"url":"([^"]+)"', corpo[inicio:]) if inicio >= 0 else None
    card = ml_do_link(primeira.group(1).replace("\\u002F", "/")) if primeira else None
    if not card:
        log(f"    link {url}: página do Mercado Livre sem produto em destaque")
        return None
    # compara com o produto que vai no link (o título da página pode ser de outro card)
    titulo = card[0].replace("-", " ")
    if not nomes_batem(titulo, nome):
        log(f"    link {url}: produto da página ('{titulo[:60]}') não bate com a oferta")
        return None
    return card


def resolver_ml_na_pagina(url, nome):
    """Sites intermediários (ex.: tempromo.app.br) mostram o produto numa página própria:
    aceita se a página tiver um único produto do Mercado Livre e o nome bater."""
    from urllib.parse import unquote
    try:
        r = requests.get(url, headers=NAVEGADOR, timeout=15, allow_redirects=True)
    except requests.RequestException:
        return None
    corpo = unquote(r.text.replace("\\/", "/"))
    achados = {m.group(2): m.group(1) for m in RE_ML_PRODUTO.finditer(corpo)}
    if len(achados) != 1:
        return None
    mlb, slug = next(iter(achados.items()))
    if not nomes_batem(slug.replace("-", " "), nome):
        log(f"    link {url}: produto do Mercado Livre ('{slug[:50]}') não bate com a oferta")
        return None
    return slug, mlb


def link_ml(slug, mlb, canal=None):
    ml = CONFIG["ml_afiliado"]
    # etiqueta por canal (criadas no Administrador de etiquetas do ML); sem etiqueta do canal usa a geral
    word = (ml.get("matt_words") or {}).get(canal) or ml.get("matt_word", "")
    afiliado = f"?matt_word={word}&matt_tool={ml['matt_tool']}"
    if mlb.startswith("MLB-"):  # anúncio avulso
        return f"https://produto.mercadolivre.com.br/{mlb}-{slug}-_JM{afiliado}"
    tipo = "up" if mlb.startswith("MLBU") else "p"
    return f"https://www.mercadolivre.com.br/{slug}/{tipo}/{mlb}{afiliado}"


# ---- escolhe a loja de cada mensagem

def produto_da_mensagem(msg, nome=""):
    """Devolve (chave, loja, dado) da primeira oferta que dá para converter:
    ("amazon:ASIN", "amazon", ASIN) ou ("shopee:ITEM", "shopee", (loja, item))."""
    ignorar = ("t.me", "telegram.org", "instagram.com", "aliexpress.com",
               "magazineluiza", "whatsapp.com")
    for url in msg["links"][:4]:
        d = dominio(url)
        if any(i in d for i in ignorar):
            continue
        if "mercadolivre.com" in d or d == "meli.la":
            if not ml_ligado():
                continue
            item = resolver_ml(url, nome)
            if item:
                return f"ml:{item[1]}", "mercadolivre", item
            continue
        if "shopee" in d or d.startswith("shope.ee"):
            if not shopee_ligada():
                continue
            item = resolver_shopee(url)
            if item:
                return f"shopee:{item[1]}", "shopee", item
            continue
        if not CONFIG.get("lojas", {}).get("amazon", True):
            continue
        asin = resolver_link(url)
        if asin:
            return f"amazon:{asin}", "amazon", asin
        if ml_ligado():
            item = resolver_ml_na_pagina(url, nome)
            if item:
                return f"ml:{item[1]}", "mercadolivre", item
    return None


def link_final(loja, dado, canal=None):
    """canal: "x", "tg" ou "site" (rastreio de vendas por origem)."""
    if loja == "amazon":
        return link_afiliado(dado, canal)
    if loja == "mercadolivre":
        return link_ml(*dado, canal=canal)
    return link_shopee(*dado)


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
    (("air fryer", "fritadeira", "cafeteira", "liquidificador", "micro-ondas", "geladeira", "panela",
      "chaleira", "sanduicheira", "mixer", "batedeira", "processador de alimentos", "grill"),
     ["Facilita a vida na cozinha pagando pouco.",
      "Cozinha equipada sem gastar muito."]),
]


PROMPT_IA = """Você escreve para o perfil "Mano, Tá Barato" no X, que posta ofertas para homens.
Escreva UMA frase curta (no máximo 95 caracteres) sobre o produto abaixo, destacando o principal
benefício ou para que ele serve no dia a dia. Tom: parceiro de quebrada, direto, linguagem simples
do Brasil (pode usar "mano", "brabo", "no grau", mas sem exagerar).
Regras: não fale de preço, desconto nem frete; não use emoji, hashtag nem aspas; não invente
números ou especificações que não estejam no texto; responda só com a frase.

Produto: {nome}
Texto original da oferta (para contexto):
{texto}"""


def chamar_ia(prompt, max_tokens=200, temperatura=0.9, json_puro=False):
    """Texto devolvido pelo Gemini (tenta os modelos do config em ordem). Sem chave ou erro: None."""
    if not GEMINI_KEY:
        return None
    config = {"temperature": temperatura, "maxOutputTokens": max_tokens,
              "thinkingConfig": {"thinkingBudget": 0}}
    if json_puro:
        config["responseMimeType"] = "application/json"
    corpo = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": config}
    for modelo in CONFIG["post"].get("modelos_ia", ["gemini-flash-latest", "gemini-flash-lite-latest"]):
        try:
            r = requests.post(GEMINI_URL.format(modelo), json=corpo, timeout=40,
                              headers={"x-goog-api-key": GEMINI_KEY})
            if r.status_code == 400 and "thinkingConfig" in corpo["generationConfig"]:
                # modelos sem "pensamento" recusam o thinkingConfig com um 400 genérico
                corpo["generationConfig"].pop("thinkingConfig", None)
                r = requests.post(GEMINI_URL.format(modelo), json=corpo, timeout=40,
                                  headers={"x-goog-api-key": GEMINI_KEY})
            if r.status_code != 200:
                log(f"  IA ({modelo}) respondeu {r.status_code}: {r.text[:150]}")
                continue
            partes = r.json()["candidates"][0]["content"]["parts"]
            return " ".join(pt.get("text", "") for pt in partes).strip()
        except Exception as e:
            log(f"  IA ({modelo}) falhou: {e}")
    return None


def frase_ia(dados, texto_original):
    """Frase de benefício escrita pelo Gemini. Sem chave ou com erro, devolve None."""
    if not CONFIG["post"].get("frase_com_ia", True):
        return None
    contexto = RE_EMOJI.sub("", texto_original)
    contexto = re.sub(r"https?://\S+", "", contexto)[:600]
    frase = chamar_ia(PROMPT_IA.format(nome=dados["nome"], texto=contexto))
    if frase is not None:
        frase = RE_EMOJI.sub("", frase).replace("#", "").strip().strip('"\'“”').strip()
        frase = re.sub(r"\s+", " ", frase.split("\n")[0]).strip()
        if not frase or "R$" in frase or "%" in frase or len(frase) > 120:
            log(f"  IA devolveu frase fora do padrão: {frase!r}")
            return None
        if frase[-1] not in ".!?":
            frase += "."
        return frase
    return None


def escolher_copy(dados, texto_original=""):
    """Frase sobre o produto, em ordem de preferência:
    1) escrita pela IA (Gemini), 2) a do próprio canal (linha com ✨),
    3) uma frase pronta pelo tipo de produto."""
    frase = frase_ia(dados, texto_original)
    if frase:
        return frase
    if dados.get("descricao"):
        return dados["descricao"]
    nome = dados["nome"].lower()
    for palavras, frases in COPIES:
        # palavra inteira: "game" não pode casar com "desligamento"
        if any(re.search(r"(?<!\w)" + re.escape(p.strip()) + r"(?!\w)", nome) for p in palavras):
            return random.choice(frases)
    return None


def montar_post(dados, link, texto_original="", loja="amazon"):
    p = CONFIG["post"]
    abertura = random.choice(p["aberturas"])
    emoji = random.choice(p["emojis"])
    hashtags = [h for h in p["hashtags"] if loja == "amazon" or h.lower() != "#amazon"]
    if loja == "shopee":
        hashtags.append("#shopee")
    elif loja == "mercadolivre":
        hashtags.append("#mercadolivre")
    random.shuffle(hashtags)
    hashtags = ["#publi"] + hashtags[: p.get("quantidade_hashtags", 2)]

    if dados["preco_de"]:
        linha_preco = f"💰 De R$ {brl(dados['preco_de'])} por R$ {brl(dados['preco_por'])}"
    else:
        linha_preco = f"💰 Por R$ {brl(dados['preco_por'])}"
    if dados["desconto"]:
        linha_preco += f" ({dados['desconto']}% OFF)"

    copy = escolher_copy(dados, texto_original) if p.get("usar_copy", True) else None
    ULTIMO_POST.update(abertura=abertura, emoji=emoji, copy=copy)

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

    # como o X conta: link = 23, emoji = 2
    def tamanho(texto):
        return tamanho_x(texto)

    nome = dados["nome"]
    # nome muito comprido (título de anúncio) fica cansativo: corta em ~80 caracteres
    if len(nome) > 80:
        nome = nome[:80].rsplit(" ", 1)[0].rstrip(" ,-") + "…"
    # a frase do produto é prioridade: primeiro encurta o nome, só depois tira a frase
    while copy and tamanho(montar(nome, copy)) > 280 and len(nome) > 45:
        nome = nome[: len(nome) - 5].rsplit(" ", 1)[0].rstrip(" ,-…") + "…"
    if copy and tamanho(montar(nome, copy)) > 280:
        copy = None
    while tamanho(montar(nome, copy)) > 280 and len(nome) > 20:
        nome = nome[: len(nome) - 5].rstrip() + "…"
    return montar(nome, copy)


# a abertura e a frase escolhidas para o X são reaproveitadas no Telegram
ULTIMO_POST = {}

NOME_LOJA = {"amazon": "Amazon", "mercadolivre": "Mercado Livre", "shopee": "Shopee"}
COMPRAR_NA = {"amazon": "na Amazon", "mercadolivre": "no Mercado Livre", "shopee": "na Shopee"}


def montar_post_telegram(dados, link, loja):
    """Legenda (HTML) e botão do post no canal do Telegram."""
    e = html.escape
    abertura = ULTIMO_POST.get("abertura", "Mano, tá barato")
    emoji = ULTIMO_POST.get("emoji", "🔥")
    copy = ULTIMO_POST.get("copy")
    nome = dados["nome"]
    if len(nome) > 140:
        nome = nome[:140].rsplit(" ", 1)[0].rstrip(" ,-") + "…"

    linhas = [f"<b>{e(abertura)} {emoji}</b>", "", e(nome)]
    if copy:
        linhas += ["", f"🔥 {e(copy)}"]
    linhas.append("")
    if dados["preco_de"]:
        linhas.append(f"❌ <s>R$ {brl(dados['preco_de'])}</s>")
    preco = f"✅ <b>R$ {brl(dados['preco_por'])}</b>"
    if dados["desconto"]:
        preco += f"  ({dados['desconto']}% OFF)"
    linhas.append(preco)
    if dados["cupom"]:
        linhas.append(f"🎟 Cupom: <code>{e(dados['cupom'])}</code>")
    linhas += ["", f"🛍 {NOME_LOJA.get(loja, loja)} · preço visto agora, pode mudar a qualquer momento"]
    cs = cfg_chamada()
    if cs:
        linhas.append(e(random.choice(cs["frases_telegram"])))
    linhas.append("#publi")
    botao = {"inline_keyboard": [[{"text": f"🛒 Comprar {COMPRAR_NA.get(loja, loja)}", "url": link}]]}
    if cs:
        botao["inline_keyboard"].append([{"text": cs["botao_telegram"], "url": cs["url"]}])
    return "\n".join(linhas), botao


def cfg_chamada():
    """Bloco chamada_site do config, ou None se desligado."""
    c = CONFIG.get("chamada_site") or {}
    return c if c.get("ligado") else None


def chamada_x():
    """Resposta que vai logo abaixo da oferta no X, chamando pro site."""
    cs = cfg_chamada()
    if not cs:
        return None
    return f"{random.choice(cs['frases_x'])}\n👉 {cs['url']}"


def telegram(metodo, dados):
    r = requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{metodo}", json=dados, timeout=30)
    resposta = r.json()
    if not resposta.get("ok"):
        raise RuntimeError(f"Telegram recusou: {resposta.get('description')}")
    return resposta["result"]


def telegram_ligado():
    return bool(TELEGRAM_TOKEN and CONFIG.get("telegram", {}).get("ligado"))


def enviar_telegram(legenda, botao, foto):
    canal = CONFIG["telegram"]["canal"]
    base = {"chat_id": canal, "parse_mode": "HTML", "reply_markup": botao}
    if foto:
        try:
            # o Telegram não consegue baixar a foto pelo link do canal de origem:
            # o bot baixa e envia o arquivo
            img = requests.get(foto, headers=NAVEGADOR, timeout=30)
            img.raise_for_status()
            r = requests.post(
                f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendPhoto",
                data={"chat_id": canal, "parse_mode": "HTML", "caption": legenda,
                      "reply_markup": json.dumps(botao, ensure_ascii=False)},
                files={"photo": ("oferta.jpg", img.content)},
                timeout=60,
            )
            resposta = r.json()
            if not resposta.get("ok"):
                raise RuntimeError(resposta.get("description"))
            return resposta["result"]["message_id"]
        except Exception as e:  # foto expirada ou recusada: vai só o texto
            log(f"  Telegram não aceitou a foto ({e}); enviando só o texto")
    return telegram("sendMessage", {**base, "text": legenda,
                                    "link_preview_options": {"is_disabled": True}})["message_id"]


# ---------------------------------------------------------------- etapa 5: Buffer

class XForaDoAr(RuntimeError):
    """O X não vai aceitar post nenhum agora: não adianta tentar a próxima oferta."""
    def __init__(self, motivo, detalhe):
        super().__init__(detalhe)
        self.motivo = motivo  # "desconectado" ou "limite"


def erro_do_buffer(prefixo, mensagem):
    texto = f"{prefixo}: {mensagem}"
    if re.search(r"disconnected|reconnect|reauthori[sz]e", str(mensagem), re.IGNORECASE):
        return XForaDoAr("desconectado", texto)
    if re.search(r"too many requests|rate.?limit", str(mensagem), re.IGNORECASE):
        return XForaDoAr("limite", texto)
    return RuntimeError(texto)


def x_liberado(historico, agora):
    """Com o X fora do ar, só testa de novo 1 vez por hora (não gasta o limite do Buffer)."""
    fora = historico.get("x_fora")
    if not fora:
        return True
    return (agora - datetime.fromisoformat(fora["ultimo_teste"])).total_seconds() >= 57 * 60


def avisar_dono(texto):
    """Mensagem privada no Telegram. True se foi entregue."""
    if not (TELEGRAM_TOKEN and TELEGRAM_AVISO_CHAT):
        log("  Aviso não enviado: falta o segredo TELEGRAM_AVISO_CHAT.")
        return False
    try:
        telegram("sendMessage", {"chat_id": TELEGRAM_AVISO_CHAT, "text": texto})
        return True
    except Exception as e:
        log(f"  Aviso não enviado ({type(e).__name__})")
        return False


AVISOS_X = {
    "desconectado": "⚠️ O X parou de postar: a conta foi desconectada no Buffer.\n"
                    "Reconecte em https://publish.buffer.com\n"
                    "Telegram e site continuam normais.",
    "limite": "⚠️ O X parou de postar: o limite de envios do Buffer estourou.\n"
              "Não precisa fazer nada, o bot testa de novo a cada hora.\n"
              "Telegram e site continuam normais.",
}


def marcar_x_fora(historico, erro, agora):
    fora = historico.setdefault("x_fora", {"desde": agora.isoformat(), "avisados": []})
    fora["motivo"] = erro.motivo
    fora["ultimo_teste"] = agora.isoformat()
    log(f"  X fora do ar ({erro.motivo}): {erro}. Próximo teste em 1 hora.")


def avisar_x_fora(historico):
    """1 aviso por motivo em cada queda; se não deu pra entregar, tenta na próxima rodada."""
    fora = historico.get("x_fora")
    if fora and fora["motivo"] not in fora["avisados"] and avisar_dono(AVISOS_X[fora["motivo"]]):
        fora["avisados"].append(fora["motivo"])


def marcar_x_voltou(historico):
    fora = historico.pop("x_fora", None)
    if fora:
        log("  X voltou a aceitar posts.")
        if fora["avisados"]:
            avisar_dono("✅ O X voltou a postar.")


def responder_numero_da_conversa():
    """Só enquanto o segredo TELEGRAM_AVISO_CHAT não existe: quem manda mensagem privada
    pro bot recebe de volta o número da própria conversa. O número nunca vai pro log."""
    if TELEGRAM_AVISO_CHAT or not TELEGRAM_TOKEN:
        return
    try:
        novas = telegram("getUpdates", {"timeout": 0, "allowed_updates": ["message"]})
        conversas = {u["message"]["chat"]["id"] for u in novas
                     if u.get("message", {}).get("chat", {}).get("type") == "private"}
        for c in conversas:
            telegram("sendMessage", {"chat_id": c, "text": f"O número desta conversa é {c}"})
        if novas:  # marca como lidas, para não responder de novo
            telegram("getUpdates", {"offset": novas[-1]["update_id"] + 1, "timeout": 0})
        log(f"Avisos: {len(conversas)} conversa(s) respondida(s)")
    except Exception as e:
        log(f"Avisos: não deu pra ler as mensagens ({type(e).__name__})")


def buffer(query, variaveis=None):
    r = requests.post(
        BUFFER_URL,
        headers={"Authorization": f"Bearer {BUFFER_KEY}", "Content-Type": "application/json"},
        json={"query": query, "variables": variaveis or {}},
        timeout=30,
    )
    if r.status_code == 429:
        raise XForaDoAr("limite", "Buffer respondeu 429 (limite de envios)")
    r.raise_for_status()
    resposta = r.json()
    if resposta.get("errors"):
        raise erro_do_buffer("Buffer respondeu com erro", resposta["errors"])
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


def enviar_oferta_x(canal_id, texto, foto, chamada):
    """Oferta no X; com chamada, vai como thread de 2 (a chamada responde a oferta)."""
    if not chamada:
        return enviar_buffer(canal_id, texto, foto)
    if not CONFIG["post"].get("usar_foto", True):
        foto = None
    rascunho = CONFIG["publicacao"]["modo"] != "automatico"
    try:
        return enviar_thread(canal_id, [(texto, foto), (chamada, None)], rascunho=rascunho)
    except XForaDoAr:
        raise
    except Exception as e:  # a chamada nunca pode impedir a oferta de sair
        log(f"  Thread com a chamada falhou ({e}); enviando só a oferta")
        return enviar_buffer(canal_id, texto, foto)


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
        raise erro_do_buffer("Buffer recusou o post", resultado["message"])
    return resultado["post"]["id"]


# ---------------------------------------------------------------- fila de engajamento

ARQ_FILA = Path(__file__).with_name("fila.yaml")
URL_IMAGENS = "https://raw.githubusercontent.com/manotabarato/manotabarato.github.io/main/fila/imagens/"


def carregar_fila():
    if not ARQ_FILA.exists():
        return []
    return yaml.safe_load(ARQ_FILA.read_text(encoding="utf-8")) or []


def vez_do_engajamento(historico):
    """Nos horários de pico do config, 1 post da fila por horário (no lugar de uma oferta)."""
    e = CONFIG.get("engajamento", {})
    if not e.get("ligado"):
        return None
    agora = datetime.now(ZoneInfo("America/Sao_Paulo"))
    if agora.hour not in e.get("horarios", []):
        return None
    marca = f"{agora.date().isoformat()}-{agora.hour}"
    if historico.get("engajamento_ultimo") == marca:
        return None
    feitos = set(historico.get("fila_postados", []))
    for item in carregar_fila():
        if str(item["id"]) not in feitos:
            return item, marca
    log("Fila de engajamento vazia: hora de um lote novo.")
    return None


def postar_engajamento(historico, canal_x, item, marca, agora):
    foto = URL_IMAGENS + item["imagem"] if item.get("imagem") else None
    post_id = enviar_buffer(canal_x, item["texto"].strip(), foto)
    historico.setdefault("fila_postados", []).append(str(item["id"]))
    historico["engajamento_ultimo"] = marca
    historico["ultimo_post"] = agora.isoformat()
    log(f"  Engajamento #{item['id']} enviado ao Buffer (post {post_id})")


# ---------------------------------------------------------------- conferência na hora de postar
# Antes de postar, abre o produto de novo e usa o preço que está valendo AGORA.
# Se não der para confirmar, ou o preço subiu demais, a oferta não sai.

def valor_brl(texto):
    achado = re.search(r"(\d{1,3}(?:\.\d{3})*(?:,\d{1,2})?|\d+(?:,\d{1,2})?)", texto or "")
    return numero(achado.group(1)) if achado else None


# por que a última conferência falhou: "bloqueada" (não deu pra abrir a página; a oferta
# fica guardada para tentar depois) ou "reprovada" (preço subiu, sumiu ou mudou de produto)
ULTIMA_CONFERENCIA = {"motivo": None}


def bloqueada(msg):
    log(msg)
    ULTIMA_CONFERENCIA["motivo"] = "bloqueada"
    return None


def conferir_amazon(asin):
    try:
        r = requests.get(f"https://www.amazon.com.br/dp/{asin}", headers=NAVEGADOR, timeout=20)
    except requests.RequestException as e:
        return bloqueada(f"    conferência {asin}: erro ao abrir ({e})")
    t = r.text
    if r.status_code >= 500 or r.status_code == 503 or "validateCaptcha" in t:
        return bloqueada(f"    conferência {asin}: Amazon não abriu a página (status {r.status_code})")
    if r.status_code != 200:
        log(f"    conferência {asin}: página não existe mais (status {r.status_code})")
        return None
    # preço da caixa de compra (o JSON aparece mais de uma vez na página)
    preco = re.search(r'"desktop_buybox_group_1":\[\{"displayPrice":"[^"]*","priceAmount":([\d.]+)', t)
    if not preco:
        log(f"    conferência {asin}: sem preço na página (indisponível?)")
        return None
    preco = float(preco.group(1))
    riscado = re.search(r'data-a-strike="true"[^>]*>\s*<span class="a-offscreen">([^<]+)<', t)
    preco_de = valor_brl(riscado.group(1)) if riscado else None
    titulo = re.search(r'id="productTitle"[^>]*>\s*([^<]+)<', t)
    foto = re.search(r'"hiRes":"(https://[^"]+)"', t) or re.search(r'data-old-hires="(https://[^"]+)"', t)
    return {"nome": html.unescape(titulo.group(1)).strip() if titulo else None,
            "preco": preco, "preco_de": preco_de if preco_de and preco_de > preco else None,
            "foto": foto.group(1) if foto else None}


def conferir_ml(texto_msg, id_esperado):
    """O Mercado Livre bloqueia a página do produto para robôs, mas a página do link do
    canal (meli.la) mostra o produto em destaque com o preço atual: confere por ela."""
    from urllib.parse import unquote
    for url in re.findall(r"https?://\S+", texto_msg or "")[:4]:
        d = dominio(url)
        if not ("mercadolivre.com" in d or d == "meli.la"):
            continue
        try:
            r = requests.get(url, headers=NAVEGADOR, timeout=20, allow_redirects=True)
        except requests.RequestException as e:
            return bloqueada(f"    conferência ML: erro ao abrir {url} ({e})")
        corpo = unquote(r.text.replace("\\u002F", "/"))
        inicio = corpo.find('"polycards":[')
        if inicio < 0:
            if "account-verification" in r.url or "suspicious" in corpo[:3000]:
                return bloqueada("    conferência ML: Mercado Livre pediu verificação")
            continue
        trecho = corpo[inicio:inicio + 30000]
        primeira = re.search(r'"url":"([^"]+)"', trecho)
        card = ml_do_link(primeira.group(1)) if primeira else None
        if not card or card[1] != id_esperado:
            log(f"    conferência ML: o link do canal agora mostra outro produto ({card and card[1]})")
            return None
        atual = re.search(r'"current_price":\{"value":([\d.]+)', trecho)
        if not atual:
            return None
        antes = re.search(r'"previous_price":\{"value":([\d.]+)', trecho[:atual.start()])
        titulo = re.search(r'"title":\{"text":"([^"]+)"', trecho)
        preco = float(atual.group(1))
        preco_de = float(antes.group(1)) if antes else None
        return {"nome": titulo.group(1) if titulo else None, "preco": preco,
                "preco_de": preco_de if preco_de and preco_de > preco else None, "foto": None}
    return None


CONFERENCIAS = {}  # chave -> (conf ou None, motivo) de cada conferência desta rodada


def oferta_confirmada(c):
    conf = _oferta_confirmada(c)
    CONFERENCIAS[c[1]] = (conf, None if conf else ULTIMA_CONFERENCIA["motivo"])
    return conf


def _oferta_confirmada(c):
    """Dados conferidos agora (preço, preço De, desconto, nome da página) ou None."""
    dados, chave, loja, dado, msg = c[:5]
    ULTIMA_CONFERENCIA["motivo"] = "reprovada"
    if loja == "amazon":
        conf = conferir_amazon(dado)
    elif loja == "mercadolivre":
        conf = conferir_ml(msg.get("texto"), dado[1])
    else:
        ULTIMA_CONFERENCIA["motivo"] = "bloqueada"
        return None  # Shopee: ainda sem como conferir
    if not conf:
        return None
    anunciado = dados.get("preco_por")
    regra = CONFIG.get("conferencia", {})
    # com cupom o canal anuncia o preço final; a página mostra o preço antes do cupom
    folga = regra.get("folga_com_cupom", 0.35) if dados.get("cupom") else regra.get("folga", 0.10)
    if anunciado and conf["preco"] > anunciado * (1 + folga):
        log(f"    conferência {chave}: preço subiu de R$ {brl(anunciado)} para R$ {brl(conf['preco'])}")
        return None
    conf["cupom"] = dados.get("cupom")
    conf["desconto"] = (round(100 * (1 - conf["preco"] / conf["preco_de"]))
                        if conf.get("preco_de") else None)
    log(f"    conferido {chave}: R$ {brl(conf['preco'])}"
        + (f" (anunciado R$ {brl(anunciado)})" if anunciado else ""))
    return conf


def dados_conferidos(dados, conf):
    """Dados do post avulso com o preço que está valendo agora."""
    novo = dict(dados)
    novo["preco_por"] = conf["preco"]
    novo["preco_de"] = conf.get("preco_de")
    novo["desconto"] = conf.get("desconto") if conf.get("desconto", 0) and conf["desconto"] > 0 else None
    return novo


# ---------------------------------------------------------------- threads

ARQ_THREADS = Path(__file__).with_name("threads.yaml")

PROMPT_THREAD = """Você escreve para o perfil "Mano, Tá Barato" no X, que posta ofertas para homens.
Esta é uma thread com o tema: {titulo}
Para cada produto abaixo, escreva:
- "nome": nome curto e claro do produto (no máximo 55 caracteres), com marca e o que é;
  nada de inventar; tire códigos, cores repetidas e palavras de anúncio.
- "frase": 1 ou 2 frases (no máximo 130 caracteres no total) dizendo por que vale a pena,
  ligada ao tema e ao ângulo do produto. Tom: parceiro de quebrada, bem-humorado, direto,
  português do Brasil ("mano", "brabo", "no grau" com moderação). Pode zoar de leve.
Regras: escreva com acentuação correta (não, família, médio); prefira "pra" a "para";
não fale de preço, desconto, frete nem cupom; sem emoji, hashtag ou aspas; não invente
especificações que não estejam no nome. Responda SÓ um JSON: uma lista na mesma ordem,
cada item {{"nome": "...", "frase": "..."}}.

Produtos:
{produtos}"""


def carregar_threads():
    if not ARQ_THREADS.exists():
        return []
    return yaml.safe_load(ARQ_THREADS.read_text(encoding="utf-8")) or []


def vez_da_thread(historico):
    """Nos horários de thread do config, devolve as threads ainda não postadas, em ordem."""
    t = CONFIG.get("threads", {})
    if not t.get("ligado"):
        return None
    agora = datetime.now(ZoneInfo("America/Sao_Paulo"))
    if agora.hour not in t.get("horarios", []):
        return None
    marca = f"{agora.date().isoformat()}-{agora.hour}"
    if historico.get("thread_ultimo") == marca:
        return None
    feitas = set(historico.get("threads_postadas", []))
    falhas = historico.get("thread_falhas", {}).get(marca, [])
    pendentes = [i for i in carregar_threads() if str(i["id"]) not in feitas]
    if not pendentes:
        log("Fila de threads vazia: hora de um lote novo.")
        return None
    # cada rodada da hora tenta uma thread diferente (a que falhou espera a próxima vez)
    for item in pendentes:
        if str(item["id"]) not in falhas:
            return item, marca
    return None


def palavra_no_nome(palavra, nome):
    p = re.sub(r"[^a-z0-9]+", " ", sem_acento(palavra)).strip()
    return re.search(r"(?<![a-z0-9])" + re.escape(p) + r"(?![a-z0-9])", nome) is not None


def encaixa(vaga, c, frescor):
    dados, _, loja = c[0], c[1], c[2]
    if loja not in vaga.get("lojas", ["amazon", "mercadolivre"]):
        return False
    if c[5] < frescor:
        return False
    nome = re.sub(r"[^a-z0-9]+", " ", sem_acento(dados["nome"]))
    if vaga.get("categorias") and categoria(dados) not in vaga["categorias"]:
        return False
    if vaga.get("palavras") and not any(palavra_no_nome(p, nome) for p in vaga["palavras"]):
        return False
    # "palavras2": tem que ter também uma destas (ex.: perfume E feminino)
    if vaga.get("palavras2") and not any(palavra_no_nome(p, nome) for p in vaga["palavras2"]):
        return False
    if any(palavra_no_nome(p, nome) for p in vaga.get("evitar", [])):
        return False
    preco = dados.get("preco_por") or 0
    return vaga.get("preco_min", 0) <= preco <= vaga.get("preco_max", 10 ** 9)


def nome_curto(nome, limite=55):
    nome = re.sub(r"\s+", " ", nome or "").strip()
    if len(nome) <= limite:
        return nome
    return nome[:limite].rsplit(" ", 1)[0].rstrip(" ,-–(") + "…"


def textos_da_thread(item, escolhidos):
    """Nome curto e frase de cada produto: IA, ou o nome da página + a frase da vaga."""
    lista = "\n".join(f"{n}. {conf['nome'] or c[0]['nome']} | ângulo: {vaga.get('angulo', item['titulo'])}"
                      for n, (vaga, c, conf) in enumerate(escolhidos, 1))
    resposta = chamar_ia(PROMPT_THREAD.format(titulo=item["titulo"], produtos=lista),
                         max_tokens=1500, temperatura=0.8, json_puro=True)
    itens = []
    try:
        itens = json.loads(re.sub(r"^```(?:json)?|```$", "", (resposta or "").strip()))
    except ValueError:
        log(f"  IA devolveu JSON inválido na thread: {(resposta or '')[:120]!r}")
    saida = []
    for n, (vaga, c, conf) in enumerate(escolhidos):
        ia = itens[n] if isinstance(itens, list) and n < len(itens) and isinstance(itens[n], dict) else {}
        nome = RE_EMOJI.sub("", str(ia.get("nome", ""))).strip()
        frase = RE_EMOJI.sub("", str(ia.get("frase", ""))).replace("#", "").strip().strip('"“”')
        if not nome or len(nome) > 70:
            nome = nome_curto(conf["nome"] or c[0]["nome"])
        if not frase or len(frase) > 160 or "R$" in frase or "%" in frase:
            frase = vaga.get("frase", "")
        saida.append((nome, frase))
    return saida


def tamanho_x(texto):
    """Tamanho como o X conta: link = 23; emoji e letras fora do latim = 2."""
    texto = re.sub(r"https?://\S+", "x" * 23, texto)
    total = 0
    for ch in texto:
        c = ord(ch)
        if c in (0xFE0F, 0x200D) or 0x1F3FB <= c <= 0x1F3FF:
            continue  # parte de um emoji já contado
        leve = (c <= 0x10FF or 0x2000 <= c <= 0x200C or 0x2010 <= c <= 0x201F
                or 0x2032 <= c <= 0x2037)
        total += 1 if leve else 2
    return total


def montar_thread(item, candidatas, agora):
    """Preenche as vagas com ofertas conferidas agora. Devolve (posts, chaves) ou None."""
    frescor = (agora - timedelta(hours=CONFIG.get("threads", {}).get("frescor_horas", 6))).isoformat()
    usados, escolhidos = set(), []
    for vaga in item["vagas"]:
        tentativas = 0
        for c in candidatas:
            if c[1] in usados or not encaixa(vaga, c, frescor):
                continue
            if tentativas >= 4:
                break
            tentativas += 1
            conf = oferta_confirmada(c)
            if conf:
                escolhidos.append((vaga, c, conf))
                usados.add(c[1])
                break
        if not any(e[0] is vaga for e in escolhidos):
            log(f"  thread {item['id']}: nenhuma oferta conferida para a vaga '{vaga.get('angulo', '?')}'")
    minimo = item.get("minimo", len(item["vagas"]))
    if len(escolhidos) < minimo:
        log(f"  thread {item['id']}: só {len(escolhidos)} de {minimo} vagas preenchidas, fica para depois")
        return None

    textos = textos_da_thread(item, escolhidos)
    precos = [conf["preco"] for _, _, conf in escolhidos]
    hora = datetime.now(ZoneInfo("America/Sao_Paulo"))
    campos = {"qtd": len(escolhidos), "menor": brl(min(precos)), "maior": brl(max(precos)),
              "hora": f"{hora.hour}h{hora.minute:02d}",
              "dias_natal": (datetime(hora.year, 12, 25, tzinfo=hora.tzinfo).date() - hora.date()).days}
    posts = [(item["abertura"].strip().format(**campos), None)]
    for (vaga, c, conf), (nome, frase) in zip(escolhidos, textos):
        if conf.get("preco_de"):
            linha = f"💰 De R$ {brl(conf['preco_de'])} por R$ {brl(conf['preco'])}"
        else:
            linha = f"💰 R$ {brl(conf['preco'])}"
        linhas = [f"{vaga.get('emoji', '🔥')} {nome}", ""]
        if frase:
            linhas += [frase, ""]
        linhas.append(linha)
        if conf.get("cupom"):
            linhas.append(f"🎟 Cupom: {conf['cupom']}")
        linhas.append(f"👉 {link_final(c[2], c[3], 'x')}")
        texto = "\n".join(linhas)
        if tamanho_x(texto) > 280 and frase:
            texto = texto.replace(frase + "\n\n", "")
        foto = c[4].get("foto") or conf.get("foto")
        if c[2] == "amazon" and conf.get("foto"):
            foto = conf["foto"]  # foto oficial da página, a mesma do link
        posts.append((texto, foto))
    for chave in ("fechamento", "pergunta"):
        if item.get(chave):
            posts.append((item[chave].strip().format(**campos), None))
    for texto, _ in posts:
        if tamanho_x(texto) > 280:
            log(f"  thread {item['id']}: post passou de 280 caracteres, ajustar o texto:\n{texto}")
            return None
    return posts, [c[1] for _, c, _ in escolhidos]


def gql(valor):
    """Converte dict/list/str/bool em literal GraphQL (chaves sem aspas)."""
    if isinstance(valor, Enum_):
        return valor.nome
    if isinstance(valor, dict):
        return "{ " + ", ".join(f"{k}: {gql(v)}" for k, v in valor.items()) + " }"
    if isinstance(valor, (list, tuple)):
        return "[" + ", ".join(gql(v) for v in valor) + "]"
    if isinstance(valor, bool):
        return "true" if valor else "false"
    return json.dumps(valor, ensure_ascii=False)


class Enum_:
    def __init__(self, nome):
        self.nome = nome


def enviar_thread(canal_id, posts, rascunho=False):
    itens = []
    for texto, foto in posts:
        it = {"text": texto}
        if foto:
            it["assets"] = [{"image": {"url": foto}}]
        itens.append(it)
    entrada = {
        "channelId": canal_id,
        "text": posts[0][0],
        "schedulingType": Enum_("automatic"),
        "mode": Enum_("addToQueue" if rascunho else "shareNow"),
        "metadata": {"twitter": {"thread": itens}},
    }
    if rascunho:
        entrada["saveToDraft"] = True
    mutacao = ("mutation { createPost(input: " + gql(entrada) + ") { "
               "... on PostActionSuccess { post { id } } ... on MutationError { message } } }")
    resultado = buffer(mutacao)["createPost"]
    if resultado.get("message"):
        raise erro_do_buffer("Buffer recusou a thread", resultado["message"])
    return resultado["post"]["id"]


def postar_thread(historico, canal_x, item, marca, candidatas, agora, teste=False):
    """Tenta montar e postar a thread. True se saiu (ou, no teste, se montou)."""
    log(f"Hora de thread: '{item['titulo']}' ({item['id']})")
    montada = montar_thread(item, candidatas, agora)
    if not montada:
        if not teste:
            falhas = historico.setdefault("thread_falhas", {})
            for k in list(falhas):
                if k != marca:
                    del falhas[k]
            falhas.setdefault(marca, []).append(str(item["id"]))
        return False
    posts, chaves = montada
    if teste:
        for n, (texto, foto) in enumerate(posts, 1):
            print(f"--- {n}/{len(posts)}" + (f"  [foto: {foto[:70]}]" if foto else ""))
            print(texto)
        return True
    post_id = enviar_thread(canal_x, posts)
    historico.setdefault("threads_postadas", []).append(str(item["id"]))
    historico["thread_ultimo"] = marca
    historico["ultimo_post"] = agora.isoformat()
    for chave in chaves:
        historico["postados"][chave] = agora.isoformat()
    log(f"  Thread {item['id']} enviada ao Buffer ({len(posts)} posts, post {post_id})")
    return True


# ---------------------------------------------------------------- rodada

def dentro_do_horario():
    h = CONFIG["publicacao"]
    agora = datetime.now(ZoneInfo("America/Sao_Paulo")).hour
    inicio, fim = h["hora_inicio"], h["hora_fim"]
    if inicio < fim:
        return inicio <= agora < fim
    # horário que passa da meia-noite (ex.: das 6h às 2h)
    return agora >= inicio or agora < fim


def hora_de_postar(historico, agora):
    """Respeita o intervalo mínimo entre posts (o cron pode atrasar uns minutos)."""
    intervalo = CONFIG["publicacao"].get("intervalo_minutos", 0)
    ultimo = historico.get("ultimo_post")
    if historico.get("x_fora"):  # X parado: o ritmo é contado pelo Telegram
        ultimo = max(ultimo or "", historico.get("telegram_ultimo") or "")
    if not intervalo or not ultimo:
        return True
    passou = (agora - datetime.fromisoformat(ultimo)).total_seconds() / 60
    return passou >= intervalo - 3


# ---- nota de 0 a 100 para escolher a melhor oferta

def sem_acento(texto):
    texto = unicodedata.normalize("NFKD", texto.lower())
    return "".join(c for c in texto if not unicodedata.combining(c))


def categoria(dados):
    """Primeira categoria do perfil cujas palavras aparecem no nome do produto."""
    nome = " " + re.sub(r"[^a-z0-9]+", " ", sem_acento(dados["nome"])) + " "
    for cat, termos in CONFIG.get("perfil", {}).items():
        for t in termos:
            if " " + re.sub(r"[^a-z0-9]+", " ", sem_acento(t)).strip() + " " in nome:
                return cat
    return None


def nota(dados, loja, quando, agora, recentes):
    """Desconto (até 40) + combina com o perfil (25) + preço de impulso (até 15)
    + novidade (até 10) + cupom (5) + variedade (até 15, perde se repetir loja/categoria)."""
    pontos = 0.0
    desconto = dados.get("desconto") or 0
    pontos += min(desconto, 60) / 60 * 40 if desconto else 12
    cat = categoria(dados)
    if cat:
        pontos += 25
    preco = dados.get("preco_por") or 0
    pontos += 15 if preco <= 300 else 10 if preco <= 1000 else 5 if preco <= 3000 else 0
    horas = CONFIG["publicacao"].get("reserva_horas", 6)
    idade = (agora - datetime.fromisoformat(quando)).total_seconds() / 3600
    pontos += max(0.0, 1 - idade / horas) * 10
    if dados.get("cupom"):
        pontos += 5
    variedade = 15
    if recentes and recentes[-1].get("loja") == loja:
        variedade -= 7
    if cat and any(r.get("categoria") == cat for r in recentes[-2:]):
        variedade -= 8
    pontos += variedade
    return round(min(pontos, 100), 1), cat


def guardar_reserva(historico, candidatas, agora):
    """As ofertas aprovadas que não foram postadas ficam guardadas para as próximas
    rodadas, até vencer (preço de oferta muda rápido)."""
    horas = CONFIG["publicacao"].get("reserva_horas", 6)
    limite = (agora - timedelta(hours=horas)).isoformat()
    reserva, vistas = [], set()
    for dados, chave, loja, dado, msg, quando in candidatas:
        if quando < limite or chave in vistas:
            continue
        vistas.add(chave)
        reserva.append({"dados": dados, "chave": chave, "loja": loja, "dado": dado,
                        "msg": {k: msg[k] for k in ("id", "canal", "texto", "foto")},
                        "quando": quando})
    historico["reserva"] = reserva[: CONFIG["publicacao"].get("reserva_maxima", 40)]


# ---------------------------------------------------------------- vitrine (site)
# Estado e miniaturas ficam em site_cache/ (guardado pelo cache do GitHub Actions,
# fora do histórico do git). O site gerado vai para _site/ e é publicado no Pages.

PASTA_CACHE = PASTA / "site_cache"
ARQ_VITRINE = PASTA_CACHE / "vitrine.json"
PASTA_THUMBS = PASTA_CACHE / "thumbs"
PASTA_MODELO = PASTA / "vitrine"
PASTA_SAIDA = PASTA / "_site"
NOME_CATEGORIA = {"gamer": "Gamer", "eletronicos": "Tech", "academia": "Academia", "estilo": "Estilo",
                  "barbearia": "Estilo", "ferramentas": "Ferramentas e carro", "churrasco": "Casa e cozinha",
                  "carro_moto": "Ferramentas e carro"}


def cfg_site():
    return CONFIG.get("site", {})


def carregar_vitrine():
    try:
        return json.loads(ARQ_VITRINE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def thumb_boa(nome):
    if not nome or not (PASTA_THUMBS / nome).exists():
        return False
    from PIL import Image
    try:
        with Image.open(PASTA_THUMBS / nome) as im:
            return min(im.size) >= 80
    except Exception:
        return False


def fazer_thumb(url, chave, trocar=False):
    """Baixa a foto e guarda uma miniatura .webp (as fotos dos canais expiram).
    Foto minúscula (o canal às vezes manda 1 pixel) é recusada."""
    if not url:
        return None
    from io import BytesIO
    from PIL import Image
    nome = hashlib.sha1(chave.encode()).hexdigest()[:16] + ".webp"
    destino = PASTA_THUMBS / nome
    if destino.exists() and not trocar and thumb_boa(nome):
        return nome
    try:
        r = requests.get(url, headers=NAVEGADOR, timeout=20)
        r.raise_for_status()
        im = Image.open(BytesIO(r.content)).convert("RGB")
        if min(im.size) < 80:
            raise ValueError(f"foto minúscula ({im.size[0]}x{im.size[1]})")
        im.thumbnail((400, 400))
        PASTA_THUMBS.mkdir(parents=True, exist_ok=True)
        im.save(destino, "WEBP", quality=72)
        return nome
    except Exception as e:
        log(f"    vitrine: sem foto para {chave} ({e})")
        return None


def visivel(e, agora):
    s = cfg_site()
    if e.get("reprovada_em"):
        return False
    if e["visto_em"] < (agora - timedelta(hours=s.get("horas_validade", 24))).isoformat():
        return False
    if e.get("conferido_em"):
        return e["conferido_em"] > (agora - timedelta(hours=s.get("conferida_vale_horas", 8))).isoformat()
    # ainda não conferida: só aparece logo depois de vista no canal
    return e["visto_em"] > (agora - timedelta(hours=s.get("horas_sem_conferir", 3))).isoformat()


def aplicar_conferencia(e, conf, motivo, agora):
    if conf:
        e["dados"] = dados_conferidos(e["dados"], conf)
        e["conferido_em"] = agora.isoformat()
        e.pop("reprovada_em", None)
        if conf.get("foto") and not thumb_boa(e.get("thumb")):
            e["thumb"] = fazer_thumb(conf["foto"], e["chave"], trocar=True) or e.get("thumb")
    elif motivo == "reprovada":
        e["reprovada_em"] = agora.isoformat()  # preço subiu, produto sumiu ou link mudou


def atualizar_vitrine(candidatas, agora):
    s = cfg_site()
    v = carregar_vitrine()
    lojas = s.get("lojas", ["amazon", "mercadolivre"])
    novas = 0
    for dados, chave, loja, dado, msg, quando in candidatas:
        if loja not in lojas:
            continue
        e = v.get(chave)
        if e and e.get("reprovada_em") and quando <= e["reprovada_em"]:
            continue  # reprovada e o canal não mandou de novo depois disso
        if not e or e.get("reprovada_em"):
            try:
                link = link_final(loja, dado, "site")
            except Exception as erro:
                log(f"    vitrine: sem link para {chave} ({erro})")
                continue
            thumb = fazer_thumb(msg.get("foto"), chave)
            if not thumb and loja == "amazon":
                # sem foto boa no canal: a conferência pega a foto da página da Amazon
                thumb = None
            elif not thumb:
                continue
            e = {"chave": chave, "loja": loja, "dado": dado, "dados": dados, "texto": msg.get("texto", ""),
                 "link": link, "thumb": thumb, "visto_em": quando}
            v[chave] = e
            novas += 1
        elif quando > e["visto_em"]:
            e["visto_em"] = quando  # o canal repetiu a oferta: continua fresca

    # o que foi conferido nesta rodada (posts do X/Telegram)
    for chave, (conf, motivo) in CONFERENCIAS.items():
        if chave in v:
            aplicar_conferencia(v[chave], conf, motivo, agora)

    # conferência contínua: as que estão há mais tempo sem conferir
    limite_conf = (agora - timedelta(hours=s.get("reconferir_horas", 3))).isoformat()
    validade = (agora - timedelta(hours=s.get("horas_validade", 24))).isoformat()
    fila = [e for e in v.values() if not e.get("reprovada_em") and e["chave"] not in CONFERENCIAS
            and e["visto_em"] > validade and (e.get("conferido_em") or "") < limite_conf]
    # nunca conferidas primeiro, depois as conferidas há mais tempo; a Amazon fica com no
    # máximo metade da rodada para não ser bloqueada
    fila.sort(key=lambda e: (e.get("conferido_em") is not None, e.get("conferido_em") or "", e["visto_em"]))
    total = s.get("conferencias_por_rodada", 16)
    amazon = [e for e in fila if e["loja"] == "amazon"][: total // 2]
    outras = [e for e in fila if e["loja"] != "amazon"]
    fila = sorted(amazon + outras[: total - len(amazon)],
                  key=lambda e: (e.get("conferido_em") is not None, e.get("conferido_em") or ""))
    conferidas = 0
    for e in fila:
        conf = oferta_confirmada((e["dados"], e["chave"], e["loja"], e["dado"], {"texto": e["texto"]}))
        aplicar_conferencia(e, conf, CONFERENCIAS[e["chave"]][1], agora)
        conferidas += 1
        time.sleep(0.5)

    # limpeza: vencidas saem, e as miniaturas que ninguém usa são apagadas
    corte = (agora - timedelta(hours=s.get("horas_validade", 24) + 12)).isoformat()
    v = {k: e for k, e in v.items() if e["visto_em"] > corte}
    usadas = {e.get("thumb") for e in v.values()}
    if PASTA_THUMBS.exists():
        for f in PASTA_THUMBS.iterdir():
            if f.name not in usadas:
                f.unlink()
    PASTA_CACHE.mkdir(exist_ok=True)
    ARQ_VITRINE.write_text(json.dumps(v, ensure_ascii=False), encoding="utf-8")
    log(f"Vitrine: {novas} nova(s), {conferidas} reconferida(s), "
        f"{sum(visivel(e, agora) for e in v.values())} no ar de {len(v)} guardadas")


def categoria_site(d):
    """Aba do site: primeiro as categorias só do site (feminino, beleza, casa), depois as do perfil."""
    nome = " " + re.sub(r"[^a-z0-9]+", " ", sem_acento(d["nome"])) + " "
    for aba, termos in cfg_site().get("categorias", {}).items():
        for t in termos:
            if " " + re.sub(r"[^a-z0-9]+", " ", sem_acento(t)).strip() + " " in nome:
                return aba
    return NOME_CATEGORIA.get(categoria(d), "Outros")


def gerar_site(agora=None):
    """Monta _site/ com a página, as miniaturas e ofertas.json (o que está valendo agora)."""
    import shutil
    agora = agora or datetime.now(timezone.utc)
    PASTA_CACHE.mkdir(exist_ok=True)
    v = carregar_vitrine()
    if PASTA_SAIDA.exists():
        shutil.rmtree(PASTA_SAIDA)
    shutil.copytree(PASTA_MODELO, PASTA_SAIDA)
    (PASTA_SAIDA / "thumbs").mkdir(exist_ok=True)
    ofertas = []
    for e in v.values():
        if not visivel(e, agora) or not thumb_boa(e.get("thumb")):
            continue
        shutil.copy2(PASTA_THUMBS / e["thumb"], PASTA_SAIDA / "thumbs" / e["thumb"])
        d = e["dados"]
        try:  # refaz o link com a etiqueta do site (entradas antigas guardavam a geral)
            e["link"] = link_final(e["loja"], e["dado"], "site")
        except Exception:
            pass
        ofertas.append({
            "nome": d["nome"], "de": d.get("preco_de"), "por": d["preco_por"], "off": d.get("desconto"),
            "cupom": d.get("cupom"), "loja": e["loja"], "link": e["link"], "foto": "thumbs/" + e["thumb"],
            "cat": categoria_site(d),
            "nota": nota(d, e["loja"], e["visto_em"], agora, [])[0],
            "visto": e["visto_em"], "conferido": e.get("conferido_em"),
        })
    ofertas.sort(key=lambda o: (o["conferido"] is not None, o["nota"]), reverse=True)
    (PASTA_SAIDA / "ofertas.json").write_text(
        json.dumps({"gerado": agora.isoformat(), "ofertas": ofertas}, ensure_ascii=False), encoding="utf-8")
    log(f"Site: {len(ofertas)} oferta(s) publicadas")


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
    so_site = []  # ofertas que só a vitrine aceita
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
        if not teste:
            placar = historico.setdefault("placar", {}).setdefault(
                canal, {"desde": agora.date().isoformat(), "lidas": 0, "aprovadas": 0, "postadas": 0})
            placar["lidas"] += len(novas)

        for msg in novas:
            dados = extrair_dados(msg["texto"])
            ok, motivo = passa_no_filtro(dados, msg["texto"])
            if not ok and motivo == "palavra bloqueada" and cfg_site().get("ligado"):
                # fora do nicho do X (feminino, beleza…), mas entra na vitrine do site
                ok_site, _ = passa_no_filtro(dados, msg["texto"], cfg_site().get("palavras_liberadas", []))
                produto = ok_site and produto_da_mensagem(msg, dados.get("nome") or "")
                if produto:
                    so_site.append((dados, produto[0], produto[1], produto[2], msg, agora.isoformat()))
                    log(f"  #{msg['id']} só pro site: {produto[0]}")
                    continue
            if not ok:
                log(f"  #{msg['id']} descartada: {motivo}")
                continue
            produto = produto_da_mensagem(msg, dados.get("nome") or "")
            if not produto:
                log(f"  #{msg['id']} descartada: não é de uma loja que convertemos")
                continue
            chave, loja, dado = produto
            if historico["postados"].get(chave, "") > janela:
                log(f"  #{msg['id']} descartada: {chave} já postado")
                continue
            candidatas.append((dados, chave, loja, dado, msg, agora.isoformat()))
            if not teste:
                historico["placar"][canal]["aprovadas"] += 1

    novas_aprovadas = len(candidatas)
    for r in historico.get("reserva", []):
        if historico["postados"].get(r["chave"], "") > janela:
            continue
        # ML guardado antes da correção de 10/12 (link podia ser de outro produto da página)
        if r["loja"] == "mercadolivre" and r["quando"] < "2026-12-10T16:50":
            continue
        candidatas.append((r["dados"], r["chave"], r["loja"], r["dado"], r["msg"], r["quando"]))

    recentes = historico.get("recentes", [])
    notas = {c[1]: nota(c[0], c[2], c[5], agora, recentes) for c in candidatas}
    candidatas.sort(key=lambda c: notas[c[1]][0], reverse=True)
    for c in candidatas[:5]:
        log(f"  nota {notas[c[1]][0]:>5} | {c[2]:<12} | {notas[c[1]][1] or '-':<12} | {c[0]['nome'][:50]}")
    canal_x = None if teste else achar_canal_x(historico)
    x_ok = teste or x_liberado(historico, agora)
    engajamento = None if (teste or not x_ok) else vez_do_engajamento(historico)
    thread = None if (teste or engajamento or not x_ok) else vez_da_thread(historico)
    thread_saiu = False
    if thread:
        # horário de thread: as vagas são preenchidas com ofertas conferidas agora
        try:
            thread_saiu = postar_thread(historico, canal_x, *thread, candidatas, agora)
            if thread_saiu:
                marcar_x_voltou(historico)
        except XForaDoAr as e:
            marcar_x_fora(historico, e, agora)
            x_ok = False
        except Exception as e:
            log(f"  Falha ao enviar a thread {thread[0]['id']}: {e}")
    if engajamento:
        # horário de pico: sai 1 post da fila no lugar da oferta desta rodada
        try:
            postar_engajamento(historico, canal_x, *engajamento, agora)
            marcar_x_voltou(historico)
        except XForaDoAr as e:
            marcar_x_fora(historico, e, agora)
            x_ok = False
            engajamento = None  # a oferta desta rodada ainda vai pro Telegram
        except Exception as e:
            log(f"  Falha ao enviar o engajamento #{engajamento[0]['id']}: {e}")
    if engajamento or thread_saiu:
        escolhidas = []
    elif teste or hora_de_postar(historico, agora):
        fila = candidatas
        if historico.get("x_fora"):
            # X parado: primeiro as que o Telegram ainda não recebeu
            no_tg = historico.get("telegram_postados", {})
            ineditas = [c for c in candidatas if no_tg.get(c[1], "") <= janela]
            fila = ineditas or (candidatas if x_ok else [])
        escolhidas = fila[: CONFIG["publicacao"]["posts_por_rodada"] + 6]
    else:
        escolhidas = []
        log("Ainda não deu o intervalo desde o último post: só guardando na reserva.")
    log(f"{novas_aprovadas} oferta(s) nova(s) aprovada(s), {len(candidatas) - novas_aprovadas} "
        f"na reserva, enviando {len(escolhidas)}")

    postadas = set()  # saem da reserva (postadas ou reprovadas na conferência)
    enviadas = 0      # só as que foram postadas de fato contam pro limite da rodada
    limite = CONFIG["publicacao"]["posts_por_rodada"]
    for dados, chave, loja, dado, msg, _ in escolhidas:
        if enviadas >= limite:
            break
        if not x_ok and (not telegram_ligado()
                         or historico.get("telegram_postados", {}).get(chave, "") > janela):
            continue  # X parado e o Telegram já recebeu: nada a enviar
        if loja in ("amazon", "mercadolivre"):
            # confere produto e preço agora; se não bater, tenta a próxima da lista
            conf = oferta_confirmada((dados, chave, loja, dado, msg))
            if not conf:
                if ULTIMA_CONFERENCIA["motivo"] == "reprovada":
                    postadas.add(chave)  # preço subiu ou mudou: sai da reserva
                continue  # não deu pra abrir a página: fica guardada e tenta depois
            dados = dados_conferidos(dados, conf)
        try:
            link = link_final(loja, dado, "x")
            link_tg = link_final(loja, dado, "tg")
        except Exception as e:
            log(f"  Falha ao gerar o link de {chave}: {e}")
            continue
        texto = montar_post(dados, link, msg["texto"], loja)
        legenda_tg, botao_tg = montar_post_telegram(dados, link_tg, loja)
        chamada = chamada_x()
        if teste:
            print("-" * 40)
            print(texto)
            print(f"[foto: {msg['foto']}]")
            if chamada:
                print("--- resposta no X ---")
                print(chamada)
            print("--- telegram ---")
            print(legenda_tg)
            for linha_bt in botao_tg["inline_keyboard"]:
                print(f"[botão: {linha_bt[0]['text']} -> {linha_bt[0]['url']}]")
            postadas.add(chave)
            enviadas += 1
            continue
        # canal do Telegram: independente do X (se o Buffer falhar, o canal recebe igual)
        foi_pro_telegram = False
        if telegram_ligado() and historico.setdefault("telegram_postados", {}).get(chave, "") <= janela:
            try:
                mid = enviar_telegram(legenda_tg, botao_tg, msg["foto"])
                historico["telegram_postados"][chave] = agora.isoformat()
                historico["telegram_ultimo"] = agora.isoformat()
                foi_pro_telegram = True
                log(f"  Enviado ao Telegram: {chave} (mensagem {mid})")
            except Exception as e:
                log(f"  Falha ao enviar {chave} ao Telegram: {e}")
        if not x_ok:
            enviadas += foi_pro_telegram  # continua na reserva, pro X quando ele voltar
            continue
        try:
            post_id = enviar_oferta_x(canal_x, texto, msg["foto"], chamada)
            marcar_x_voltou(historico)
            historico["postados"][chave] = agora.isoformat()
            historico["ultimo_post"] = agora.isoformat()
            historico["recentes"] = (historico.get("recentes", []) + [
                {"loja": loja, "categoria": notas[chave][1]}])[-3:]
            canal_msg = msg.get("canal")
            if canal_msg in historico.get("placar", {}):
                historico["placar"][canal_msg]["postadas"] += 1
            postadas.add(chave)
            enviadas += 1
            log(f"  Enviado ao Buffer: {chave} (post {post_id})")
            time.sleep(3)
        except XForaDoAr as e:
            marcar_x_fora(historico, e, agora)
            x_ok = False
            enviadas += foi_pro_telegram
        except Exception as e:
            log(f"  Falha ao enviar {chave}: {e}")

    if not teste:
        avisar_x_fora(historico)
        responder_numero_da_conversa()
        postadas |= {k for k, v in historico["postados"].items() if v == agora.isoformat()}
        if cfg_site().get("ligado"):
            try:
                atualizar_vitrine(candidatas + so_site, agora)
            except Exception as e:  # a vitrine nunca derruba os posts
                log(f"Vitrine: erro ({e})")
        guardar_reserva(historico, [c for c in candidatas if c[1] not in postadas], agora)
        log(f"Reserva: {len(historico['reserva'])} oferta(s) guardada(s)")
        salvar_historico(historico)


def mostrar_placar():
    placar = carregar_historico().get("placar", {})
    print(f"{'canal':<20} {'desde':<11} {'lidas':>6} {'aprovadas':>9} {'postadas':>8}")
    for canal, p in sorted(placar.items(), key=lambda x: -x[1]["postadas"]):
        print(f"{canal:<20} {p['desde']:<11} {p['lidas']:>6} {p['aprovadas']:>9} {p['postadas']:>8}")


if __name__ == "__main__":
    if "--placar" in sys.argv:
        mostrar_placar()
        sys.exit()
    if "--thread" in sys.argv:
        # prévia: monta a thread com as ofertas da reserva, conferidas agora, sem postar
        alvo = sys.argv[sys.argv.index("--thread") + 1]
        h = carregar_historico()
        h.setdefault("postados", {})
        agora_ = datetime.now(timezone.utc)
        cands = [(r["dados"], r["chave"], r["loja"], r["dado"], r["msg"], r["quando"])
                 for r in h.get("reserva", [])]
        recentes_ = h.get("recentes", [])
        cands.sort(key=lambda c: nota(c[0], c[2], c[5], agora_, recentes_)[0], reverse=True)
        item = next(i for i in carregar_threads() if str(i["id"]) == alvo)
        postar_thread(h, None, item, "previa", cands, agora_, teste=True)
        sys.exit()
    modo_teste = "--teste" in sys.argv
    if not modo_teste and not BUFFER_KEY:
        sys.exit("Falta o segredo BUFFER_API_KEY.")
    rodada(teste=modo_teste)
    if not modo_teste and cfg_site().get("ligado"):
        gerar_site()
