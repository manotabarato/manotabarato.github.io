"""
Bot "Mano, Tá Barato"
Garimpa ofertas da Amazon em canais públicos do Telegram, troca o link pela
nossa tag de afiliado e envia o post para o Buffer publicar no X.

Roda a cada 20 minutos, acionado pelo cron-job.org (ver .github/workflows/bot.yml).
Versão 11 (Amazon + Shopee com ou sem API + Mercado Livre + frase por IA + leitura de preço linha a linha).
Configurações ficam em config.yaml. A memória fica em historico.json.
"""

import hashlib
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


def link_afiliado(asin):
    return f"https://www.amazon.com.br/dp/{asin}?tag={CONFIG['amazon_tag']}"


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


def link_ml(slug, mlb):
    ml = CONFIG["ml_afiliado"]
    afiliado = f"?matt_word={ml.get('matt_word', '')}&matt_tool={ml['matt_tool']}"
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


def link_final(loja, dado):
    if loja == "amazon":
        return link_afiliado(dado)
    if loja == "mercadolivre":
        return link_ml(*dado)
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


def frase_ia(dados, texto_original):
    """Frase de benefício escrita pelo Gemini. Sem chave ou com erro, devolve None."""
    if not GEMINI_KEY or not CONFIG["post"].get("frase_com_ia", True):
        return None
    contexto = RE_EMOJI.sub("", texto_original)
    contexto = re.sub(r"https?://\S+", "", contexto)[:600]
    corpo = {
        "contents": [{"parts": [{"text": PROMPT_IA.format(nome=dados["nome"], texto=contexto)}]}],
        "generationConfig": {"temperature": 0.9, "maxOutputTokens": 200,
                             "thinkingConfig": {"thinkingBudget": 0}},
    }
    for modelo in CONFIG["post"].get("modelos_ia", ["gemini-flash-latest", "gemini-flash-lite-latest"]):
        try:
            r = requests.post(GEMINI_URL.format(modelo), json=corpo, timeout=30,
                              headers={"x-goog-api-key": GEMINI_KEY})
            if r.status_code == 400 and "thinkingConfig" in corpo["generationConfig"]:
                # modelos sem "pensamento" recusam o thinkingConfig com um 400 genérico
                corpo["generationConfig"].pop("thinkingConfig", None)
                r = requests.post(GEMINI_URL.format(modelo), json=corpo, timeout=30,
                                  headers={"x-goog-api-key": GEMINI_KEY})
            if r.status_code != 200:
                log(f"  IA ({modelo}) respondeu {r.status_code}: {r.text[:150]}")
                continue
            partes = r.json()["candidates"][0]["content"]["parts"]
            frase = " ".join(pt.get("text", "") for pt in partes).strip()
        except Exception as e:
            log(f"  IA ({modelo}) falhou: {e}")
            continue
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


# ---------------------------------------------------------------- fila de engajamento

ARQ_FILA = Path(__file__).with_name("fila.yaml")
URL_IMAGENS = "https://raw.githubusercontent.com/matheusrochalab/manotabaratobot/main/fila/imagens/"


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
        if not teste:
            placar = historico.setdefault("placar", {}).setdefault(
                canal, {"desde": agora.date().isoformat(), "lidas": 0, "aprovadas": 0, "postadas": 0})
            placar["lidas"] += len(novas)

        for msg in novas:
            dados = extrair_dados(msg["texto"])
            ok, motivo = passa_no_filtro(dados, msg["texto"])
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
    engajamento = None if teste else vez_do_engajamento(historico)
    if engajamento:
        # horário de pico: sai 1 post da fila no lugar da oferta desta rodada
        escolhidas = []
        try:
            postar_engajamento(historico, canal_x, *engajamento, agora)
        except Exception as e:
            log(f"  Falha ao enviar o engajamento #{engajamento[0]['id']}: {e}")
    elif teste or hora_de_postar(historico, agora):
        escolhidas = candidatas[: CONFIG["publicacao"]["posts_por_rodada"]]
    else:
        escolhidas = []
        log("Ainda não deu o intervalo desde o último post: só guardando na reserva.")
    log(f"{novas_aprovadas} oferta(s) nova(s) aprovada(s), {len(candidatas) - novas_aprovadas} "
        f"na reserva, enviando {len(escolhidas)}")

    postadas = set()
    for dados, chave, loja, dado, msg, _ in escolhidas:
        try:
            link = link_final(loja, dado)
        except Exception as e:
            log(f"  Falha ao gerar o link de {chave}: {e}")
            continue
        texto = montar_post(dados, link, msg["texto"], loja)
        if teste:
            print("-" * 40)
            print(texto)
            print(f"[foto: {msg['foto']}]")
            continue
        try:
            post_id = enviar_buffer(canal_x, texto, msg["foto"])
            historico["postados"][chave] = agora.isoformat()
            historico["ultimo_post"] = agora.isoformat()
            historico["recentes"] = (historico.get("recentes", []) + [
                {"loja": loja, "categoria": notas[chave][1]}])[-3:]
            canal_msg = msg.get("canal")
            if canal_msg in historico.get("placar", {}):
                historico["placar"][canal_msg]["postadas"] += 1
            postadas.add(chave)
            log(f"  Enviado ao Buffer: {chave} (post {post_id})")
            time.sleep(3)
        except Exception as e:
            log(f"  Falha ao enviar {chave}: {e}")

    if not teste:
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
    modo_teste = "--teste" in sys.argv
    if not modo_teste and not BUFFER_KEY:
        sys.exit("Falta o segredo BUFFER_API_KEY.")
    rodada(teste=modo_teste)
