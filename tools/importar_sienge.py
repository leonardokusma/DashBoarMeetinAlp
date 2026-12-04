"""Importa um relatório do Sienge ("Fluxo de Caixa por Plano de Contas", 1 página por placa) para a Base de Dados.

Rodar:  python tools/importar_sienge.py "Dados/Despesas G1/<arquivo>.pdf" 2026-11
Depois: python tools/build_dataset.py  e  npm test

Substitui as linhas do mês em despesas_g1_sienge.csv, despesas_g1_sienge_excluidas.csv e conferencia_sienge.csv.
Regras (as mesmas de ago a out):
- só saídas (grupo 2) e só contas filhas (tipo R); contas pai (T) e receitas ignoradas;
- impostos fora (2.04.* e 2.98.*), mantidos só INSS (2.04.02.01) e FGTS (2.04.02.03);
- ajuda de custo colaboradores (2.01.04.13) x 0,5.
Confere, por placa, soma das filhas = total de saídas do PDF (tolerância R$ 0,02).
"""
import calendar
import csv
import pathlib
import re
import sys

import pymupdf

ROOT = pathlib.Path(__file__).resolve().parent.parent
BD = ROOT / "Dados" / "Base de Dados"
MANTIDOS_2_04 = ("2.04.02.01", "2.04.02.03")
AJUDA_CUSTO = "2.01.04.13"
MOTIVO_IMPOSTO = "Imposto/tributo ou retenção de imposto - desconsiderado (mantidos só INSS e FGTS)"
CODE_RE = re.compile(r"^\d(\.\d{2})*$")
NUM_RE = re.compile(r"^-?[\d.]+,\d{2}$")


def numero(s):
    return float(s.replace(".", "").replace(",", "."))


def ler_pdf(pdf):
    """Uma entrada por página: centro de custo, tipo de análise e contas (código, nome, tipo T/R, valor do mês)."""
    blocos = []
    for page in pymupdf.open(pdf):
        lines = [l.strip() for l in page.get_text().splitlines() if l.strip()]
        cc = next(l for l in lines if l.startswith("Centro de custo")).replace("Centro de custo", "").strip()
        tipo = next(l for l in lines if l.startswith("Tipo de an")).split()[-1]
        contas, i = [], 0
        while i < len(lines):
            if not CODE_RE.match(lines[i]):
                i += 1
                continue
            code, j, nome = lines[i], i + 1, []
            while lines[j] not in ("T", "R"):
                nome.append(lines[j])
                j += 1
            if not NUM_RE.match(lines[j + 1]):
                raise SystemExit(f"{cc}: conta {code} sem valor")
            contas.append({"codigo": code, "conta": " ".join(nome), "tipo": lines[j], "valor": numero(lines[j + 1])})
            i = j + 2
        blocos.append({"cc": cc, "placa": cc.split(" - ")[1].strip(), "tipo": tipo, "contas": contas})
    return blocos


def ler_csv(nome):
    with open(BD / nome, encoding="utf-8-sig", newline="") as f:
        r = csv.reader(f, delimiter=";")
        header = next(r)
        return header, list(r)


def gravar_csv(nome, header, rows):
    with open(BD / nome, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, delimiter=";", lineterminator="\r\n")
        w.writerow(header)
        w.writerows(rows)


def fmt(v):
    return repr(round(v, 2) + 0.0)


def main():
    pdf, mes = pathlib.Path(sys.argv[1]), sys.argv[2]
    ano, m = map(int, mes.split("-"))
    ini, fim = f"{mes}-01", f"{mes}-{calendar.monthrange(ano, m)[1]:02d}"
    blocos = sorted(ler_pdf(pdf), key=lambda b: b["placa"])

    h_d, desp = ler_csv("despesas_g1_sienge.csv")
    h_x, excl = ler_csv("despesas_g1_sienge_excluidas.csv")
    h_c, conf = ler_csv("conferencia_sienge.csv")
    desp = [r for r in desp if r[1] != mes]
    excl = [r for r in excl if r[1] != mes]
    conf = [r for r in conf if r[2] != mes]
    prox_d = max(int(r[0]) for r in desp) + 1
    prox_x = max(int(r[0][1:]) for r in excl) + 1

    total_usado = total_imp = 0.0
    for b in blocos:
        nomes = {c["codigo"]: c["conta"] for c in b["contas"]}
        filhas = [c for c in b["contas"] if c["tipo"] == "R" and c["codigo"].startswith("2")]
        saidas = next(c["valor"] for c in b["contas"] if c["codigo"] == "2")
        soma = sum(c["valor"] for c in filhas)
        imp = 0.0
        for c in filhas:
            cod = c["codigo"]
            pai = cod.rsplit(".", 1)[0]
            grupo = nomes.get(".".join(cod.split(".")[:2]), "")
            base = [mes, b["placa"], b["cc"], b["tipo"], ini, fim, cod, c["conta"], pai, nomes.get(pai, ""), grupo, fmt(c["valor"])]
            if (cod.startswith("2.04") and cod not in MANTIDOS_2_04) or cod.startswith("2.98"):
                excl.append([f"X{prox_x:03d}", *base, MOTIVO_IMPOSTO, pdf.name])
                prox_x += 1
                imp += c["valor"]
                continue
            fator, trat = (0.5, "Ajuda de custo reduzida à metade (x0,5)") if cod == AJUDA_CUSTO else (1.0, "Valor integral")
            desp.append([str(prox_d), *base, trat, repr(fator), fmt(c["valor"] * fator), "Sienge (PDF)", pdf.name])
            prox_d += 1
            total_usado += c["valor"] * fator
        total_imp += imp
        dif = round(soma - saidas, 2)
        conf.append([pdf.name, b["cc"], mes, b["tipo"], fmt(saidas), fmt(soma), fmt(dif), fmt(imp), fmt(soma - imp), "0"])
        print(f"{b['cc']:22} saídas {saidas:>11,.2f}  filhas {soma:>11,.2f}  dif {dif:+.2f}  impostos fora {imp:>9,.2f}")
        if abs(dif) > 0.021:
            raise SystemExit(f"{b['cc']}: soma das filhas não bate com o total de saídas (dif {dif}). Nada gravado.")

    gravar_csv("despesas_g1_sienge.csv", h_d, desp)
    gravar_csv("despesas_g1_sienge_excluidas.csv", h_x, excl)
    gravar_csv("conferencia_sienge.csv", h_c, conf)
    print(f"{mes}: {len(blocos)} placas, despesas G1 R$ {total_usado:,.2f}, impostos fora R$ {total_imp:,.2f}")


if __name__ == "__main__":
    main()
