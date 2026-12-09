#!/usr/bin/env python3
"""
Coleta automática de posts e métricas do Facebook e do Instagram (Meta Graph API)
para o Dashboard de Redes da FPF.

- Usa o token do usuário do sistema "fpf_dashboard" (variável de ambiente META_TOKEN).
- Lê todas as Páginas atribuídas a ele e o Instagram ligado a cada Página.
- Grava um CSV por conta em dados/facebook/ e dados/instagram/, no mesmo formato
  das exportações manuais do Meta Business Suite, que o dashboard já sabe ler.

O token nunca é impresso. Variáveis opcionais:
  META_GRAPH_VERSION  versão da Graph API (padrão: v23.0)
  META_DIAS           quantos dias para trás coletar (padrão: 60)
"""

import csv
import json
import os
import re
import sys
import time
import unicodedata
from datetime import datetime, timedelta, timezone

import requests

GRAPH_VERSION = os.environ.get("META_GRAPH_VERSION", "v23.0")
GRAPH = f"https://graph.facebook.com/{GRAPH_VERSION}"
DIAS = int(os.environ.get("META_DIAS", "60"))
RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
PASTA_DADOS = os.path.join(RAIZ, "dados")
FUSO_BR = timezone(timedelta(hours=-3))

# Colunas idênticas às da exportação do Meta Business Suite (lidas por processMetaCSV)
COLUNAS = [
    "Horário de publicação", "Data", "Link permanente", "Descrição",
    "Nome de usuário da conta", "Nome da Página", "Tipo de post",
    "Visualizações", "Curtidas", "Comentários", "Compartilhamentos", "Salvamentos",
]

# Métricas tentadas em ordem; a Meta renomeia/descontinua métricas com frequência,
# então usamos a primeira que a API aceitar.
IG_METRICAS = ["views", "saved", "shares"]
FB_METRICAS_VIEWS = ["post_media_view", "post_impressions", "post_video_views"]


class ErroGraph(Exception):
    pass


def _token():
    token = os.environ.get("META_TOKEN", "").strip()
    if not token:
        sys.exit("ERRO: variável META_TOKEN não definida (configure o secret no GitHub).")
    return token


def _limpar(msg):
    """Remove qualquer token que apareça em mensagens de erro."""
    return re.sub(r"access_token=[^&\s\"']+", "access_token=***", str(msg))


def graph_get(caminho, params, token, tentativas=4):
    url = caminho if caminho.startswith("http") else f"{GRAPH}/{caminho.lstrip('/')}"
    params = dict(params or {})
    if "access_token=" not in url:
        params["access_token"] = token
    for n in range(tentativas):
        try:
            r = requests.get(url, params=params, timeout=60)
        except requests.RequestException as e:
            if n == tentativas - 1:
                raise ErroGraph(_limpar(e))
            time.sleep(2 ** n * 5)
            continue
        if r.status_code == 200:
            return r.json()
        try:
            erro = r.json().get("error", {})
        except ValueError:
            erro = {"message": r.text[:300]}
        codigo = erro.get("code")
        # Limite de chamadas ou erro temporário: espera e tenta de novo
        if codigo in (4, 17, 32, 613, 80001, 80002) or erro.get("is_transient") or r.status_code >= 500:
            if n < tentativas - 1:
                time.sleep(2 ** n * 30)
                continue
        raise ErroGraph(_limpar(f"{r.status_code} {erro.get('message')} (code {codigo})"))
    raise ErroGraph("falha após várias tentativas")


def paginar(caminho, params, token, ate=None, campo_data=None):
    """Percorre a paginação; para quando os itens ficam mais antigos que `ate`."""
    dados = graph_get(caminho, params, token)
    while True:
        for item in dados.get("data", []):
            if ate and campo_data and item.get(campo_data):
                if parse_data(item[campo_data]) < ate:
                    return
            yield item
        prox = dados.get("paging", {}).get("next")
        if not prox:
            return
        dados = graph_get(prox, None, token)


def parse_data(texto):
    # Formato da Graph API: 2026-12-07T18:00:00+0000
    return datetime.strptime(texto, "%Y-%m-%dT%H:%M:%S%z")


def data_br(texto):
    return parse_data(texto).astimezone(FUSO_BR).strftime("%Y-%m-%d %H:%M")


def slug(texto):
    t = unicodedata.normalize("NFD", str(texto)).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "_", t).strip("_") or "conta"


def insights(objeto_id, metricas, token):
    """Busca métricas uma a uma quando a chamada conjunta falha (métrica inválida)."""
    resultado = {}
    try:
        dados = graph_get(f"{objeto_id}/insights", {"metric": ",".join(metricas)}, token)
        for m in dados.get("data", []):
            valores = m.get("values") or [{}]
            resultado[m["name"]] = m.get("total_value", {}).get("value", valores[0].get("value", 0))
        return resultado
    except ErroGraph:
        pass
    for metrica in metricas:
        try:
            dados = graph_get(f"{objeto_id}/insights", {"metric": metrica}, token)
            for m in dados.get("data", []):
                valores = m.get("values") or [{}]
                resultado[m["name"]] = m.get("total_value", {}).get("value", valores[0].get("value", 0))
        except ErroGraph:
            continue
    return resultado


def numero(v):
    if isinstance(v, dict):  # algumas métricas vêm quebradas por tipo
        return sum(numero(x) for x in v.values())
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------- Instagram

def tipo_ig(media):
    produto = (media.get("media_product_type") or "").upper()
    tipo = (media.get("media_type") or "").upper()
    if produto == "REELS" or tipo == "VIDEO":
        return "Reels"
    if tipo == "CAROUSEL_ALBUM":
        return "Carrossel"
    return "Imagem"


def coletar_instagram(ig_id, usuario, token, desde):
    linhas = []
    campos = "id,caption,timestamp,permalink,media_type,media_product_type,like_count,comments_count"
    for media in paginar(f"{ig_id}/media", {"fields": campos, "limit": 50}, token, ate=desde, campo_data="timestamp"):
        if (media.get("media_product_type") or "").upper() == "STORY":
            continue
        met = insights(media["id"], IG_METRICAS, token)
        linhas.append({
            "Horário de publicação": data_br(media["timestamp"]),
            "Data": "Total",
            "Link permanente": media.get("permalink", ""),
            "Descrição": media.get("caption", ""),
            "Nome de usuário da conta": usuario,
            "Nome da Página": "",
            "Tipo de post": tipo_ig(media),
            "Visualizações": numero(met.get("views")),
            "Curtidas": numero(media.get("like_count")),
            "Comentários": numero(media.get("comments_count")),
            "Compartilhamentos": numero(met.get("shares")),
            "Salvamentos": numero(met.get("saved")),
        })
    return linhas


# ----------------------------------------------------------------- Facebook

def tipo_fb(post):
    anexos = (post.get("attachments") or {}).get("data") or [{}]
    tipo = (anexos[0].get("media_type") or anexos[0].get("type") or "").lower()
    if "video" in tipo or "reel" in tipo:
        return "Vídeo"
    if "album" in tipo or "carousel" in tipo:
        return "Carrossel"
    return "Foto"


def link_fb(post):
    return post.get("permalink_url", "")


def coletar_facebook(pagina, rotulo_conta, token_pagina, desde):
    linhas = []
    campos = ("id,message,created_time,permalink_url,attachments{media_type,type},"
              "shares,reactions.summary(total_count).limit(0),comments.summary(total_count).limit(0)")
    for post in paginar(f"{pagina['id']}/published_posts", {"fields": campos, "limit": 50},
                        token_pagina, ate=desde, campo_data="created_time"):
        met = insights(post["id"], FB_METRICAS_VIEWS, token_pagina)
        views = next((numero(met[m]) for m in FB_METRICAS_VIEWS if m in met), 0)
        linhas.append({
            "Horário de publicação": data_br(post["created_time"]),
            "Data": "Total",
            "Link permanente": link_fb(post),
            "Descrição": post.get("message", ""),
            "Nome de usuário da conta": "",
            "Nome da Página": rotulo_conta,
            "Tipo de post": tipo_fb(post),
            "Visualizações": views,
            "Curtidas": numero((post.get("reactions") or {}).get("summary", {}).get("total_count")),
            "Comentários": numero((post.get("comments") or {}).get("summary", {}).get("total_count")),
            "Compartilhamentos": numero((post.get("shares") or {}).get("count")),
            "Salvamentos": 0,
        })
    return linhas


# --------------------------------------------------------------------- Main

def gravar_csv(plataforma, conta, linhas):
    pasta = os.path.join(PASTA_DADOS, plataforma)
    os.makedirs(pasta, exist_ok=True)
    caminho = os.path.join(pasta, f"api_{plataforma}_{slug(conta)}.csv")
    linhas.sort(key=lambda l: l["Horário de publicação"], reverse=True)
    with open(caminho, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUNAS)
        w.writeheader()
        w.writerows(linhas)
    return caminho


def main():
    token = _token()
    desde = datetime.now(timezone.utc) - timedelta(days=DIAS)
    paginas = list(paginar("me/accounts", {
        "fields": "id,name,username,access_token,instagram_business_account{id,username}",
        "limit": 100,
    }, token))
    if not paginas:
        sys.exit("ERRO: nenhuma Página atribuída ao usuário do sistema. Confira as atribuições no Business Suite.")

    resumo, falhas = [], []
    for pagina in paginas:
        ig = pagina.get("instagram_business_account") or {}
        rotulo = ig.get("username") or pagina.get("name")
        token_pagina = pagina.get("access_token") or token

        # Tenta com o page token; se falhar (conta em portfólio parceiro pode não
        # devolver page token válido para published_posts), tenta com o token do sistema.
        ultimo_erro = None
        for tk in dict.fromkeys([token_pagina, token]):
            try:
                linhas = coletar_facebook(pagina, rotulo, tk, desde)
                gravar_csv("facebook", rotulo, linhas)
                resumo.append(f"Facebook  {pagina.get('name')}: {len(linhas)} posts")
                ultimo_erro = None
                break
            except ErroGraph as e:
                ultimo_erro = e
        if ultimo_erro is not None:
            msg = f"Facebook  {pagina.get('name')}: {ultimo_erro}"
            falhas.append(msg)
            print(f"::warning::{msg}")

        if ig.get("id"):
            try:
                linhas = coletar_instagram(ig["id"], ig.get("username", ""), token, desde)
                gravar_csv("instagram", ig.get("username", ig["id"]), linhas)
                resumo.append(f"Instagram @{ig.get('username')}: {len(linhas)} posts")
            except ErroGraph as e:
                msg = f"Instagram @{ig.get('username')}: {e}"
                falhas.append(msg)
                print(f"::warning::{msg}")

    print(f"Coleta dos últimos {DIAS} dias (Graph API {GRAPH_VERSION}):")
    for l in resumo:
        print("  OK   ", l)
    for l in falhas:
        print("  FALHA", l)
    if not resumo:
        sys.exit(1)


if __name__ == "__main__":
    main()
