"""Teste: o GitHub consegue ler preço na página da Amazon? (apagar depois)"""
import re, sys, requests
sys.path.insert(0, ".")
import bot
for asin in ["B076N2S8FV", "B0CPXZHF8F", "B0H5FJ88PT", "B09HXWRWB4", "B0DHLBLFXQ"]:
    for tentativa in range(2):
        r = requests.get(f"https://www.amazon.com.br/dp/{asin}", headers=bot.NAVEGADOR, timeout=20)
        t = r.text
        precos = re.findall(r'"priceAmount":([\d.]+)', t)[:2]
        tit = re.search(r'id="productTitle"[^>]*>\s*([^<]{0,50})', t)
        print(asin, r.status_code, len(t), "captcha" if "captcha" in t.lower() else "ok", precos, tit and tit.group(1).strip())
