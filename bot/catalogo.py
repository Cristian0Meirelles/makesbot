"""
Monta o catálogo (1x por dia): varre as lojas por categoria + lançamentos e
guarda marca, produto, cor, foto, preço e estoque. O site usa isso no
autocompletar e na comparação de preços.
"""
from __future__ import annotations

import datetime as dt
import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

from collections import Counter, defaultdict

from . import lojas as L
from .classificar import chave_produto, familia_cor, tom_de_pele
from .util import Oferta, normalizar, url_codificada

log = logging.getLogger("catalogo")

# termo de busca -> categoria
TERMOS = {
    "lip oil": "Óleo labial", "lip balm": "Balm labial", "lápis de olho": "Lápis de olhos",
    "blush": "Blush", "batom": "Batom", "gloss": "Gloss", "lip tint": "Lip tint", "lapis labial": "Lápis labial",
    "base": "Base", "corretivo": "Corretivo", "po facial": "Pó", "iluminador": "Iluminador",
    "bronzer": "Bronzer", "contorno": "Contorno", "paleta de sombras": "Sombra", "sombra": "Sombra",
    "mascara de cilios": "Máscara de cílios", "delineador": "Delineador", "sobrancelha": "Sobrancelha",
    "primer": "Primer", "fixador de maquiagem": "Fixador",
}
# palavras no nome/categoria da loja -> categoria (a ordem importa)
PISTAS = [
    ("contorno labial", "Lápis labial"), ("contorno de boca", "Lápis labial"), ("lapis de boca", "Lápis labial"),
    ("lip pencil", "Lápis labial"), ("delineador labial", "Lápis labial"), ("lapis de contorno", "Lápis labial"),
    ("lip tint", "Lip tint"), ("tint", "Lip tint"), ("gloss", "Gloss"), ("lapis labial", "Lápis labial"),
    ("lip liner", "Lápis labial"), ("batom", "Batom"), ("lipstick", "Batom"), ("blush", "Blush"),
    ("iluminador", "Iluminador"), ("highlighter", "Iluminador"), ("bronzer", "Bronzer"), ("contorno", "Contorno"),
    ("corretivo", "Corretivo"), ("concealer", "Corretivo"), ("primer", "Primer"), ("fixador", "Fixador"),
    ("setting spray", "Fixador"), ("base", "Base"), ("foundation", "Base"), ("po ", "Pó"), ("powder", "Pó"),
    ("paleta", "Sombra"), ("sombra", "Sombra"), ("eyeshadow", "Sombra"), ("mascara", "Máscara de cílios"),
    ("rimel", "Máscara de cílios"), ("delineador", "Delineador"), ("eyeliner", "Delineador"),
    ("sobrancelha", "Sobrancelha"), ("brow", "Sobrancelha"),
]
# marcas procuradas uma a uma (pega produtos que não aparecem nas buscas por tipo)
MARCAS = ["MAC", "Fenty Beauty", "Dior", "Too Faced", "Benefit", "NARS", "Rare Beauty", "Huda Beauty",
          "Charlotte Tilbury", "Urban Decay", "Clinique", "Lancôme", "Estée Lauder", "Make Up For Ever", "Bobbi Brown",
          "Bruna Tavares", "Boca Rosa", "Vult", "Ruby Rose", "Quem Disse Berenice", "Océane", "Make B", "Payot",
          "Dailus", "Mari Maria", "Latika", "Vizzela", "Franciny Ehlke", "Melu", "Catharine Hill", "Max Love",
          "Tracta", "NYX", "Maybelline", "Loreal", "Revlon", "Eudora", "Natura", "Avon", "Sephora Collection",
          "Kylie", "Anastasia Beverly Hills", "Givenchy", "Yves Saint Laurent", "Armani", "Shiseido", "Elf",
          "Makiê", "Nina Secrets", "Pausa Para Feminices", "Karen Bachini", "Jequiti", "Hinode", "Avon"]
PAGINAS_POR_TERMO = 20     # até 20 x 50 = 1000 produtos por tipo/marca em cada loja VTEX
PAGINAS_SHOPIFY = 8        # 8 x 250 produtos
LIMPAR_APOS = dt.timedelta(days=2)


# não é maquiagem (mesmo que o nome tenha "blush", "batom" etc.)
NAO_MAQUIAGEM = ["perfume", "parfum", "eau de", "toilette", "colonia", "body splash", "deo ", "desodorante",
                 "pincel", "pinceis", "esponja", "escova", "hidratante", "shampoo", "condicionador", "sabonete",
                 "necessaire", "nécessaire", "creme para", "locao", "oleo corporal", "protetor solar", "esmalte",
                 "tintura", "coloracao", "removedor", "demaquilante", "algodao", "apontador", "espelho", "organizador",
                 "estojo vazio", "mascara facial", "mascara de argila", "mascara capilar", "serum facial"]


# Expressões de tipo usadas no título pelas lojas. "Hidratante" também descreve
# o acabamento de maquiagem. Acessórios e produtos de cabelo continuam excluídos.
TIPOS_NO_NOME = (
    ("lapis de olhos", "Lápis de olhos"), ("lapis de olho", "Lápis de olhos"),
    ("lapis para olhos", "Lápis de olhos"), ("eye pencil", "Lápis de olhos"),
    ("lapis para labios", "Lápis labial"), ("lapis de labios", "Lápis labial"),
    ("lip oil", "Óleo labial"), ("oleo labial", "Óleo labial"),
    ("lip balm", "Balm labial"), ("balm labial", "Balm labial"), ("hidratante labial", "Balm labial"),
    ("bb cream", "Base"), ("cc cream", "Base"), ("bruma fixadora", "Fixador"),
)
def categoria_recuperada(produto):
    nome = " " + normalizar(produto) + " "
    if any(x in nome for x in (" kit ", " combo ", " duo pack ", " capilar ", " cabelo ", " fios ",
                                " hair ", " brush ", " para unhas ", " de unha ", " refil vazio ")):
        return None
    sem_adjetivo = nome.replace(" hidratante ", " ")
    if any(" " + normalizar(x) in sem_adjetivo for x in NAO_MAQUIAGEM):
        return None
    for termo, categoria in TIPOS_NO_NOME:
        if f" {termo} " in nome:
            return categoria
    if " hidratante " in nome:
        for termo, categoria in (("batom", "Batom"), ("lipstick", "Batom"), ("base", "Base"),
                                 ("primer", "Primer"), ("corretivo", "Corretivo"), ("gloss", "Gloss")):
            if f" {termo} " in nome and " a base de " not in nome:
                return categoria
    return None


def categoria_de(o: Oferta, termo_cat: str | None) -> str:
    nome = " " + normalizar(o.extra.get("produto") or o.titulo) + " "
    recuperada = categoria_recuperada(nome)
    if recuperada:
        return recuperada
    tipo_nome = nome.replace(" batom hidratante ", " batom ")
    if any(" " + normalizar(x) in tipo_nome for x in NAO_MAQUIAGEM):
        return "Outro"
    marca = normalizar(o.extra.get("marca"))
    if " skinfinish colourstruck " in nome and (marca in {"mac", "m a c", "mac cosmetics"} or " mac " in nome):
        return "Blush"
    texto = nome + normalizar(o.extra.get("categorias")) + " "
    for pista, cat in PISTAS:
        if f" {pista}" in texto:
            return cat
    return termo_cat or "Outro"


def linha_catalogo(o: Oferta, categoria: str, agora: dt.datetime, afiliado: str) -> dict:
    marca = (o.extra.get("marca") or "").strip() or None
    if marca and normalizar(marca) in ("nao disponivel", "generico", "generica", "sem marca", "outros", "outras marcas"):
        marca = None
    produto = (o.extra.get("produto") or o.titulo).strip()
    cor = (o.extra.get("cor") or "").strip() or None
    if cor and re.fullmatch(r"(\d+([.,]\d+)?\s*(un|und|unid|unidades?|ml|g|gr|kg|oz)|[uú]nic[oa]|padr[aã]o|u|default( title)?|sem cor)", cor, re.I):
        cor = None
    nome_loja, cor_loja = produto, cor
    # Preserva o título do anúncio e indexa também a grafia usada pela loja.
    if normalizar(marca) in {"mac", "m a c", "mac cosmetics", "m a c cosmetics"}:
        marca = "MAC"
        produto = re.sub(r"m[.·]a[.·]c", "MAC", produto, flags=re.I)
    if marca == "MAC" and categoria == "Batom" and normalizar(produto) == "batom hidratante brilhante lustreglass sheer shine":
        produto = "Batom Hidratante Lustreglass Mac Sheershine"
    if marca == "MAC" and categoria == "Blush":
        if chave_produto(marca, produto) in {"mac|blush powder", "mac|blush colourstruck po skinfinish"}:
            produto = "Powder Blush"
            if normalizar(cor) == "film noir buff":
                cor = "Film Noir"
    aliases = f"{nome_loja} {cor_loja or ''}" if (nome_loja, cor_loja) != (produto, cor) else ""
    url_af = afiliado.replace("{url_enc}", url_codificada(o.url)).replace("{url}", o.url) if afiliado else None
    return {
        "loja": o.loja, "marca": marca, "produto": produto[:200], "cor": cor and cor[:120],
        "categoria": categoria, "titulo": o.titulo[:300], "url": o.url, "url_afiliado": url_af,
        "imagem": o.imagem, "preco": o.preco, "disponivel": o.disponivel,
        "busca": normalizar(f"{marca or ''} {produto} {cor or ''} {categoria} {o.loja} {aliases}")[:500],
        "grupo": chave_produto(marca, produto),
        "familia": familia_cor(cor, o.titulo),
        "tom": tom_de_pele(cor, categoria),
        "atualizado_em": agora.isoformat(),
    }


def varrer_loja(loja: dict, agora: dt.datetime) -> list[dict]:
    nome, dominio, tipo = loja["nome"], loja.get("dominio", ""), loja.get("tipo", "auto")
    afiliado = loja.get("afiliado") or ""
    linhas: dict[str, dict] = {}

    exigir = [normalizar(x) for x in loja.get("exigir_categoria") or []]

    def guardar(ofertas, termo_cat):
        for o in ofertas or []:
            if exigir and not any(x in normalizar(o.extra.get("categorias")) for x in exigir):
                continue  # loja de departamento: só a seção de beleza
            if o.url not in linhas:
                linhas[o.url] = linha_catalogo(o, categoria_de(o, termo_cat), agora, afiliado)

    if tipo == "mercadolivre":
        for termo, cat in TERMOS.items():
            try:
                guardar(L.buscar_mercadolivre(nome, termo, loja.get("somente_oficial", True)), cat)
            except (L.LojaBloqueada, requests.RequestException) as erro:
                log.warning("%s: coleta interrompida em %s (%s)", nome, termo, str(erro) if isinstance(erro, L.LojaBloqueada) else type(erro).__name__)
                return []
        return list(linhas.values())

    if tipo in ("auto", "shopify"):
        try:
            for pagina in range(1, PAGINAS_SHOPIFY + 1):
                res = L.catalogo_shopify(nome, dominio, pagina)
                if res is None:
                    if linhas:
                        raise RuntimeError(f"{nome}: paginação Shopify interrompida")
                    break
                guardar(res, None)
                if len(res) == 0:
                    break
            if linhas:
                log.info("%s (shopify): %d itens", nome, len(linhas))
                return list(linhas.values())
        except (requests.RequestException, L.LojaBloqueada) as e:
            if linhas or tipo == "shopify":
                raise
            log.info("%s shopify: %s", nome, e)

    if tipo in ("auto", "vtex"):
        try:
            if L.pagina_vtex(nome, dominio, "maquiagem", 0, 0) is None:
                log.info("%s: não é VTEX/Shopify, pulando", nome)
                return []
            guardar(L.pagina_vtex(nome, dominio, "maquiagem", 0, 49, novidades=True), None)  # lançamentos
            maximo = int(loja.get("paginas") or PAGINAS_POR_TERMO)
            buscas = list(TERMOS.items()) + [(m, None) for m in dict.fromkeys(MARCAS)]
            for termo, cat in buscas:
                for p in range(maximo):
                    try:
                        res = L.pagina_vtex(nome, dominio, termo, p * 50, p * 50 + 49)
                    except (requests.RequestException, L.LojaBloqueada) as e:
                        raise RuntimeError(f"{nome}: falha na consulta de {termo}") from e
                    if res is None:
                        raise RuntimeError(f"{nome}: sem resposta para {termo}")
                    antes = len(linhas)
                    guardar(res, cat)
                    # parou de vir produto novo (ou acabou a lista): próxima busca
                    if not res or len(linhas) == antes or p * 50 + 50 >= 2500:
                        break
        except (requests.RequestException, L.LojaBloqueada) as e:
            raise RuntimeError(f"{nome}: falha na leitura VTEX") from e
    log.info("%s: %d itens", nome, len(linhas))
    return list(linhas.values())


def montar_vitrine(linhas: list[dict], agora: dt.datetime) -> list[dict]:
    """Um item por produto (juntando lojas e cores): melhor preço, lojas, cores e tons."""
    grupos: dict[str, list[dict]] = defaultdict(list)
    for l in linhas:
        if l.get("categoria") and l["categoria"] != "Outro":
            grupos[l["grupo"]].append(l)
    saida = []
    for grupo, ls in grupos.items():
        disp = [l for l in ls if l["disponivel"]]
        com_preco = [l for l in (disp or ls) if l.get("preco")]
        melhor = min(com_preco, key=lambda l: l["preco"]) if com_preco else (disp or ls)[0]
        img = next((l["imagem"] for l in disp if l.get("imagem")), None) or next((l["imagem"] for l in ls if l.get("imagem")), None)
        nome = Counter(l["produto"] for l in ls).most_common(1)[0][0]
        marca = Counter(l["marca"] for l in ls if l.get("marca")).most_common(1)
        cat = Counter(l["categoria"] for l in ls).most_common(1)[0][0]
        saida.append({
            "grupo": grupo, "marca": marca[0][0] if marca else None, "nome": nome, "categoria": cat,
            "imagem": img, "preco_min": melhor.get("preco"), "loja_min": melhor["loja"],
            "url_min": melhor.get("url_afiliado") or melhor["url"],
            "lojas": sorted({l["loja"] for l in ls}), "lojas_disponiveis": sorted({l["loja"] for l in disp}),
            "n_lojas": len({l["loja"] for l in ls}), "n_cores": len({normalizar(l.get("cor")) for l in ls}),
            "disponivel": bool(disp),
            "familias": sorted({l["familia"] for l in ls if l.get("familia")}),
            "tons": sorted({l["tom"] for l in ls if l.get("tom")}),
            "busca": " ".join(sorted({w for l in ls for w in l["busca"].split()}))[:1500],
            "atualizado_em": agora.isoformat(),
        })
    return saida


def atualizar_catalogo(cfg: dict, salvar, limpar, agora: dt.datetime | None = None,
                       salvar_vitrine=None, limpar_vitrine=None, extras_vitrine=None) -> int:
    agora = agora or dt.datetime.now(dt.timezone.utc)
    lojas = [l for l in cfg.get("lojas", []) if l.get("tipo") != "mercadolivre" and l["nome"] != "MAC Cosmetics"]
    total = 0
    todas: list[dict] = []
    pendentes = []
    with ThreadPoolExecutor(4) as ex:
        tarefas = {ex.submit(varrer_loja, loja, agora): loja["nome"] for loja in lojas}
        for tarefa in as_completed(tarefas):
            nome = tarefas[tarefa]
            try:
                linhas = tarefa.result()
            except Exception as erro:
                log.warning("%s: leitura interrompida (%s)", nome, erro)
                linhas = []
            if not linhas:
                pendentes.append(nome)
            todas.extend(linhas)
            total += len(linhas)
            log.info("%s: consulta encerrada, %d registros", nome, len(linhas))
    if pendentes:
        raise RuntimeError(f"{len(lojas)} lojas consultadas. Publicação suspensa. "
                           f"Sem leitura completa: {', '.join(sorted(pendentes))}")
    # feeds oficiais de afiliados (Awin): MAC, Beleza na Web, Boticário, Natura...
    from .feeds import baixar_awin
    feed = []
    for o in baixar_awin():
        cat = categoria_de(o, None)
        if cat == "Outro":
            continue
        l = linha_catalogo(o, cat, agora, "")
        l["url_afiliado"] = o.url_afiliado
        feed.append(l)
    if feed:
        vistos = {}
        for l in feed:
            vistos[(l["loja"], l["url"])] = l
        feed = list(vistos.values())
        todas.extend(feed)
        total += len(feed)
        log.info("Feeds de afiliados: %d itens de maquiagem", len(feed))
    # ofertas adicionadas à mão (TikTok Shop etc.)
    from .manuais import linhas_catalogo as manuais
    man = manuais(cfg, agora)
    if man:
        todas.extend(man)
        total += len(man)
        log.info("Ofertas manuais: %d", len(man))
    # itens que outro robô mantém (ex.: catálogo do TikTok Shop, 2x por dia) entram na vitrine também
    if extras_vitrine:
        try:
            extras = extras_vitrine() or []
            todas.extend(extras)
            log.info("Itens de outros robôs na vitrine: %d", len(extras))
        except Exception as e:  # noqa: BLE001
            raise RuntimeError("Falha ao carregar ofertas dos coletores especializados") from e
    if total:
        publicaveis = {(l["loja"], l["url"]): l for l in todas[:total]}
        salvar(list(publicaveis.values()))
    limpar(agora - LIMPAR_APOS)
    if salvar_vitrine:
        vit = montar_vitrine(todas, agora)
        salvar_vitrine(vit)
        if limpar_vitrine:
            limpar_vitrine(agora - dt.timedelta(seconds=1))  # tudo que não veio nesta rodada sai
        log.info("Vitrine: %d produtos (juntando lojas e cores)", len(vit))
    log.info("Catálogo atualizado: %d itens", total)
    return total
