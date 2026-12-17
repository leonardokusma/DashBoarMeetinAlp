"""Importa a planilha mensal de faturamento (FaturamentoG1ALP-MM-AAAA*.xlsx) para a Base de Dados, enquanto
não há fichas de acerto do mês. Quando as fichas saírem, tools/importar_fichas.py substitui estas linhas.

Rodar:  python tools/importar_planilha.py "Dados/<planilha>.xlsx" 2026-11
Depois: python tools/build_dataset.py  e  npm test

Lê:
- aba Base: um frete por linha com CT-e numérico e placa da frota (linhas abaixo do TOTAL também contam;
  linhas TOCO e de total ficam fora);
- aba Faturamento por Placa: combustível, parcela e manutenção/IPVA/seguro de cada placa (os itens da
  manutenção vêm da fórmula da célula, ex. =1882,76+170+46,57).
Regras (decisão do usuário em 17/12/2026: a planilha manda em receita e descontos Alp; os PDFs Sienge só nas contas G1):
- faturamento, despesa ALP e Livre G1 = valores da aba Faturamento por Placa, mesmo digitados (status PLANILHA em
  conferencia.csv, comparando com soma dos CT-e / % do contrato / fórmula);
- se o faturamento difere da soma dos CT-e, entra uma linha "Ajuste (planilha)" em fretes.csv com a diferença;
- se o Livre G1 difere da fórmula (valor somado à mão), entra um ajuste em Manutenção/IPVA/Seguro (descontos_alp.csv);
- despesas G1 = Sienge do mês (despesas_g1_sienge.csv), se já importado; extras Adm do mês, rateadas por 8.
  Se o mês não tiver extras em despesas_extras_adm.csv, repete as do mês anterior (salário TS, aluguel, telefone).
Substitui as linhas do mês em fretes.csv, descontos_alp.csv, resumo_mes_placa.csv, resumo_mensal.csv,
conferencia.csv e (só se faltarem) despesas_extras_adm.csv.
"""
import collections
import datetime
import pathlib
import re
import sys
import unicodedata

import openpyxl

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from importar_fichas import MESES_PT, PCT_CONTRATO, PCT_PADRAO, br, f2, gravar_csv, ler_csv, substituir_mes  # noqa: E402

PLACAS = ["SEI2B55", "SEI2B56", "SEI2B52", "SEI0H92", "JCG8H84", "JCF7A22", "JCF7A27", "JCG0H51"]
# Nomes da planilha -> nome usado na base (as fichas usam o nome completo da cidade)
CIDADES = {"SAO MATHEUS": "SAO MATEUS DO SUL", "SAO MATEUS": "SAO MATEUS DO SUL", "SAO LOURENCO": "SAO LOURENCO DO OESTE"}
# Correções confirmadas pelo usuário sobre valores da planilha: (mês, placa) -> campo -> (valor, motivo)
CORRECOES = {
    ("2026-11", "JCF7A27"): {"parc": (10000.0, "Uma parcela só (confirmado pelo usuário em 04/12/2026); a planilha lança R$ 20.000")},
}
UF_EXTRA = {"SAO JOSE DOS CAMPOS": "SP", "MAUA": "SP", "JOINVILLE": "SC", "CHAPECO": "SC", "PALHOCA": "SC"}


def sem_acento(s):
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")


def cidade(s):
    c = " ".join(sem_acento(str(s or "")).upper().split())
    return CIDADES.get(c, c)


def data_iso(v, mes):
    if isinstance(v, datetime.datetime):
        return v.date().isoformat()
    m = re.match(r"(\d{1,2})/(\d{1,2})/+(\d{4})", str(v or ""))
    if m:
        return f"{m[3]}-{int(m[2]):02d}-{int(m[1]):02d}"
    return f"{mes}-01"


def itens_formula(f):
    """'=662.36+401.26' -> [662.36, 401.26]; número -> [número]."""
    if isinstance(f, (int, float)):
        return [float(f)]
    s = str(f or "").lstrip("=")
    if not re.fullmatch(r"[\d.+\s]+", s):
        raise SystemExit(f"Fórmula de manutenção que não é só soma de valores: {f}")
    return [float(x) for x in s.split("+") if x.strip()]


def categoria_manutencao(placa, valor, historico):
    """Classifica um item de manutenção sem descrição pelo histórico das fichas (mesma placa e valor; depois só o valor)."""
    for chave in ((placa, round(valor, 2)), (None, round(valor, 2))):
        if chave in historico:
            return historico[chave]
    if valor < 60:
        return ("Seguro", "Seguro por CT-e")
    return ("Manutenção", "Manutenção/serviços")


def main(arquivo, mes):
    arq = pathlib.Path(arquivo)
    ano, mm = mes.split("-")
    fonte = f"Planilha {MESES_PT[int(mm)]}/{ano}"
    wb = openpyxl.load_workbook(arq, data_only=True)
    wf = openpyxl.load_workbook(arq)

    # ---------- fretes (aba Base) ----------
    fretes_x = []
    for r in wb["Base"].iter_rows(min_row=3, values_only=True):
        placa = str(r[4] or "").strip().upper()
        if placa not in PLACAS or not isinstance(r[3], (int, float)) or not isinstance(r[9], (int, float)):
            continue
        fretes_x.append({"nf": re.sub(r"\D", "", str(r[0] or "")), "data": data_iso(r[1], mes), "motorista": str(r[2] or "").strip(),
                         "cte": int(r[3]), "placa": placa, "carreta": str(r[5] or "").strip().upper(), "origem": cidade(r[6]),
                         "destino": cidade(r[7]), "peso": r[8], "valor": f2(float(r[9])), "obs": str(r[10] or "").strip()})
    dup = [c for c, n in collections.Counter(f["cte"] for f in fretes_x).items() if n > 1]
    if dup:
        raise SystemExit(f"CT-e repetido na aba Base: {dup}")

    # ---------- resumo por placa (aba Faturamento por Placa) ----------
    ws, wsf = wb["Faturamento por Placa"], wf["Faturamento por Placa"]
    planilha = {}
    for i in range(1, ws.max_row + 1):
        placa = str(ws.cell(i, 2).value or "").strip().upper()
        if placa in PLACAS:
            planilha[placa] = {"fretes": ws.cell(i, 3).value, "fat": ws.cell(i, 5).value, "alp": ws.cell(i, 6).value,
                               "comb": float(ws.cell(i, 7).value or 0), "parc": float(ws.cell(i, 8).value or 0),
                               "manut": itens_formula(wsf.cell(i, 9).value), "livre": ws.cell(i, 10).value}
    correcoes = []
    for (m, placa), campos in CORRECOES.items():
        if m == mes:
            for campo, (valor, motivo) in campos.items():
                if abs(planilha[placa][campo] - valor) < 0.005:
                    continue  # a planilha já traz o valor certo
                correcoes.append((placa, campo, planilha[placa][campo], valor, motivo))
                planilha[placa][campo] = valor
    faltam = [p for p in PLACAS if p not in planilha]
    if faltam:
        raise SystemExit(f"Placas sem linha na aba Faturamento por Placa: {faltam}")

    cf, fretes = ler_csv("fretes.csv")
    cd, descontos = ler_csv("descontos_alp.csv")
    cr, resumo = ler_csv("resumo_mes_placa.csv")
    cm, mensal = ler_csv("resumo_mensal.csv")
    cc, conf = ler_csv("conferencia.csv")
    ce, extras = ler_csv("despesas_extras_adm.csv")
    _, sienge = ler_csv("despesas_g1_sienge.csv")
    _, sienge_excl = ler_csv("despesas_g1_sienge_excluidas.csv")

    uf = {}
    for r in fretes:
        uf[r["origem_cidade"]] = r["origem_uf"]
        uf[r["destino_cidade"]] = r["destino_uf"]
    uf.update({k: v for k, v in UF_EXTRA.items() if k not in uf})
    historico = {}
    for r in descontos:
        if r["grupo"] == "Manutenção/IPVA/Seguro" and r["mes_ref"] < mes and float(r["valor"]) > 0:
            v = round(float(r["valor"]), 2)
            historico[(r["placa"], v)] = (r["categoria"], r["subcategoria"])
            historico.setdefault((None, v), (r["categoria"], r["subcategoria"]))

    # extras Adm: repete o mês anterior se o mês ainda não tiver
    extras_mes = [e for e in extras if e["mes_ref"] == mes]
    extras_novas = False
    if not extras_mes:
        ant = max(e["mes_ref"] for e in extras if e["mes_ref"] < mes)
        for e in [e for e in extras if e["mes_ref"] == ant]:
            n = dict(e, mes_ref=mes, data=mes + e["data"][7:], fonte=f"Repetido de {ant} (sem lançamento do mês em DespesaasExtras.xlsx)")
            extras.append(n)
            extras_mes.append(n)
        extras_novas = True
    extras_total = f2(sum(float(e["valor"]) for e in extras_mes))
    rateio = f2(extras_total / len(PLACAS))

    sienge_pl = collections.defaultdict(float)
    for r in sienge:
        if r["mes_ref"] == mes:
            sienge_pl[r["placa"]] += float(r["valor"])
    tem_sienge = bool(sienge_pl)

    novos_fretes, novos_desc, novos_resumo, novas_conf, avisos = [], [], [], [], []
    for placa in PLACAS:
        fx = sorted((f for f in fretes_x if f["placa"] == placa), key=lambda f: (f["data"], f["cte"]))
        p = planilha[placa]
        for f in fx:
            novos_fretes.append({
                "mes_ref": mes, "fonte": fonte, "placa": placa, "tipo_receita": "Frete (CT-e)", "cte": f["cte"], "nf_cliente": f["nf"],
                "data": f["data"], "cliente": "", "origem_cidade": f["origem"], "origem_uf": uf.get(f["origem"], ""),
                "destino_cidade": f["destino"], "destino_uf": uf.get(f["destino"], ""), "peso_kg": f["peso"] or "",
                "motorista": f["motorista"], "carreta": f["carreta"], "valor_frete": f["valor"], "obs": f["obs"], "arquivo_origem": arq.name})
        # Receita e descontos Alp = valores da aba Faturamento por Placa, mesmo digitados (decisão do usuário, 17/12/2026).
        fat_fretes = f2(sum(f["valor"] for f in fx))
        fat = f2(float(p["fat"] or 0))
        if abs(fat - fat_fretes) >= 0.005:
            novos_fretes.append({
                "mes_ref": mes, "fonte": fonte, "placa": placa, "tipo_receita": "Ajuste (planilha)", "cte": "", "nf_cliente": "",
                "data": f"{mes}-01", "cliente": "", "origem_cidade": "", "origem_uf": "", "destino_cidade": "", "destino_uf": "", "peso_kg": "",
                "motorista": "", "carreta": "", "valor_frete": f2(fat - fat_fretes),
                "obs": f"Faturamento da aba Faturamento por Placa (R$ {br(fat)}) difere da soma dos CT-e da aba Base (R$ {br(fat_fretes)})",
                "arquivo_origem": arq.name})
        peso = sum(f["peso"] or 0 for f in fx)
        pct = PCT_CONTRATO.get(placa, PCT_PADRAO)
        alp_regra = f2(fat_fretes * pct)
        alp = f2(float(p["alp"] or 0))
        alp_ok = abs(alp - alp_regra) <= 0.05
        manut = f2(sum(p["manut"]))
        livre_formula = f2(fat - alp - p["comb"] - p["parc"] - manut)
        livre = f2(float(p["livre"] or 0))
        ajuste_livre = f2(livre - livre_formula)
        if abs(ajuste_livre) < 0.02:  # só arredondamento de centavo
            livre, ajuste_livre = livre_formula, 0.0
        if ajuste_livre:
            manut = f2(manut - ajuste_livre)
        desc_tot = f2(p["comb"] + p["parc"] + manut)
        sg = f2(sienge_pl[placa]) if tem_sienge else None

        base = {"mes_ref": mes, "fonte": fonte, "placa": placa, "data": f"{mes}-01", "natureza": "Débito", "observacao": "",
                "fornecedor": "", "tipo_doc": "Planilha", "num_doc": "", "quantidade": "", "hodometro": "", "secao_ficha": "",
                "alerta": "", "arquivo_origem": arq.name}
        novos_desc.append(dict(base, grupo="Combustível", categoria="Combustível", subcategoria="Combustível (total da planilha)",
                               descricao="Combustível do mês (aba Faturamento por Placa)", valor=f2(p["comb"])))
        novos_desc.append(dict(base, grupo="Parcela", categoria="Parcela", subcategoria="Parcela do veículo", descricao="Parcela do mês",
                               valor=f2(p["parc"]), alerta=("Planilha lança 2 parcelas no mês; a confirmar com a ficha" if p["parc"] > 10000 else ""),
                               observacao=next((c[4] for c in correcoes if c[0] == placa and c[1] == "parc"), "")))
        for v in p["manut"]:
            cat, sub = categoria_manutencao(placa, v, historico)
            novos_desc.append(dict(base, grupo="Manutenção/IPVA/Seguro", categoria=cat, subcategoria=sub,
                                   descricao="Item da fórmula de manutenção da planilha", observacao="Categoria pelo histórico das fichas", valor=f2(v)))
        if abs(ajuste_livre) >= 0.005:
            novos_desc.append(dict(base, natureza="Crédito" if ajuste_livre > 0 else "Débito", grupo="Manutenção/IPVA/Seguro",
                                   categoria="Ajuste da planilha", subcategoria="Ajuste manual no Livre G1",
                                   descricao=f"Valor somado à mão na fórmula do Livre G1 da planilha ({'+' if ajuste_livre > 0 else '-'}{br(abs(ajuste_livre))})",
                                   observacao="Mantido por decisão do usuário (17/12/2026)", valor=f2(-ajuste_livre)))

        novos_resumo.append({
            "mes_ref": mes, "placa": placa, "qtd_fretes": len(fx), "qtd_lancamentos_sem_cte": 0, "peso_kg": f2(float(peso)) if peso else "",
            "faturamento_bruto": fat, "pct_alp": pct, "valor_alp": alp, "combustivel": f2(p["comb"]), "parcela": f2(p["parc"]),
            "manutencao_ipva_seguro": manut, "total_descontos": desc_tot, "livre_g1": livre,
            "despesas_g1_sienge": "" if sg is None else sg, "despesas_extras_adm_rateio": rateio,
            "resultado_g1": "" if sg is None else f2(livre - sg - rateio),
            "sienge_status": "Comprometido" if tem_sienge else "", "descontos_completos": "Não (planilha, a confirmar com a ficha)", "fonte": "Planilha"})

        # valor_ficha_ou_excel = pela regra (soma dos CT-e, % do contrato, fórmula); valor_base = o da planilha, que é o usado
        for item, vx, vb, st, ob in (
            ("Total frete", fat_fretes, fat, "OK" if abs(fat - fat_fretes) < 0.005 else "PLANILHA",
             "" if abs(fat - fat_fretes) < 0.005 else "Faturamento digitado na planilha; difere da soma dos CT-e da aba Base (linha 'Ajuste (planilha)' em fretes.csv)"),
            ("Quantidade de fretes", float(p["fretes"] or 0), float(len(fx)), "OK" if p["fretes"] == len(fx) else "DIVERGE",
             "" if p["fretes"] == len(fx) else "Fretes da aba Base, inclusive abaixo do TOTAL"),
            ("Contrato (% Alp)", alp_regra, alp, "OK" if alp_ok else "PLANILHA",
             "" if alp_ok else f"Planilha cobra {alp / fat_fretes:.1%} dos CT-e; contrato seria {pct:.0%} (R$ {br(alp_regra)}); vale a planilha"),
            ("Livre G1", livre_formula, livre, "OK" if abs(ajuste_livre) < 0.005 else "PLANILHA",
             "" if abs(ajuste_livre) < 0.005 else f"Fórmula da planilha soma {br(ajuste_livre)} à mão; mantido (ajuste em descontos_alp.csv)"),
        ):
            novas_conf.append({"mes_ref": mes, "placa": placa, "item": item, "valor_ficha_ou_excel": f2(vx), "valor_base": f2(vb),
                               "diferenca": f2(vb - vx), "status": st, "observacao": ob})
            if st != "OK":
                avisos.append(f"{placa} {item}: planilha {br(vx)} -> base {br(vb)} ({st}) {ob}")
        for pl, campo, vx, vb, motivo in correcoes:
            if pl == placa:
                item = {"parc": "Parcela", "comb": "Combustível"}.get(campo, campo)
                novas_conf.append({"mes_ref": mes, "placa": placa, "item": item, "valor_ficha_ou_excel": f2(vx), "valor_base": f2(vb),
                                   "diferenca": f2(vb - vx), "status": "CORRIGIDO", "observacao": motivo})
                avisos.append(f"{placa} {item}: planilha {br(vx)} -> base {br(vb)} (CORRIGIDO) {motivo}")

    # resumo mensal
    soma = lambda k: f2(sum(float(r[k]) for r in novos_resumo))
    livre_m = soma("livre_g1")
    sg_m = f2(sum(sienge_pl.values())) if tem_sienge else None
    imp = f2(sum(float(r["valor_relatorio"]) for r in sienge_excl if r["mes_ref"] == mes))
    rm = {"mes_ref": mes, "faturamento_bruto": soma("faturamento_bruto"), "valor_alp": soma("valor_alp"), "combustivel": soma("combustivel"),
          "parcela": soma("parcela"), "manutencao_ipva_seguro": soma("manutencao_ipva_seguro"), "total_descontos_alp": soma("total_descontos"),
          "livre_g1": livre_m, "despesas_g1_antes_do_corte": "" if sg_m is None else sg_m, "corte_ajuda_custo": 0.0 if tem_sienge else "",
          "despesas_g1_sienge": "" if sg_m is None else sg_m, "da_qual_estimada": 0.0 if tem_sienge else "", "impostos_desconsiderados": imp,
          "despesas_extras_adm": extras_total, "resultado_g1": "" if sg_m is None else f2(livre_m - sg_m - extras_total),
          "obs": f"{fonte}: a confirmar com as fichas de acerto"}
    if tem_sienge:
        corte = sum(float(r["valor_relatorio"]) - float(r["valor"]) for r in sienge if r["mes_ref"] == mes)
        rm["despesas_g1_antes_do_corte"] = f2(sg_m + corte)
        rm["corte_ajuda_custo"] = f2(-corte)
    mensal = [r for r in mensal if r["mes_ref"] != mes] + [rm]
    mensal.sort(key=lambda r: r["mes_ref"])

    gravar_csv("fretes.csv", cf, substituir_mes(fretes, mes, novos_fretes, "id_frete"))
    gravar_csv("descontos_alp.csv", cd, substituir_mes(descontos, mes, novos_desc, "id_desconto"))
    gravar_csv("resumo_mes_placa.csv", cr, substituir_mes(resumo, mes, novos_resumo))
    gravar_csv("resumo_mensal.csv", cm, mensal)
    gravar_csv("conferencia.csv", cc, substituir_mes(conf, mes, novas_conf))
    if extras_novas:
        for i, e in enumerate(extras, 1):
            e["id_extra"] = i
        gravar_csv("despesas_extras_adm.csv", ce, extras)

    for a in avisos:
        print("AVISO", a)
    if extras_novas:
        print(f"AVISO extras Adm de {mes} repetidas do mês anterior: R$ {br(extras_total)}")
    print(f"{mes}: {sum(1 for f in novos_fretes if f['cte'] != '')} fretes", {k: rm[k] for k in ("faturamento_bruto", "valor_alp", "combustivel", "parcela",
                                                                     "manutencao_ipva_seguro", "livre_g1", "despesas_g1_sienge", "resultado_g1")})


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
