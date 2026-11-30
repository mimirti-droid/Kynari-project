#!/usr/bin/env python3
"""space_audit.py — auditoría EN SECO del espacio que ocupa kynari.io.

Solo lee (GET y HEAD). No borra ni cambia nada.

Qué saca:
  1. Borradores y programados: título, antigüedad, archivos que usan y cuáles
     de esos archivos no usa ningún artículo publicado (lo que se liberaría
     al borrar el borrador).
  2. Si se le pasa un inventario de archivos del volumen (--inventory, una
     ruta por línea tipo `images/2026/11/foo.jpg`), los archivos que no
     referencia NADA: ni artículos, ni páginas, ni borradores, ni ajustes,
     ni etiquetas, ni autores.

Ghost no tiene un endpoint para listar los archivos subidos, por eso el
inventario viene de fuera.

Salida: tabla en markdown (stdout y resumen del job) y JSON con el detalle.

Uso:
    export GHOST_ADMIN_KEY='id:secret'
    python space_audit.py [--inventory inventario.txt] [--out audit.json]
"""
import argparse
import json
import os
import re
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import requests

import ghost_api

SITE = ghost_api.API_URL.rstrip("/")

# /content/images/size/w600/format/avif/2026/11/foo.jpg -> images/2026/11/foo.jpg
REF_RE = re.compile(r"/content/((?:images|media|files)/[^\s\"'()<>?#\\]+)")
VARIANT_RE = re.compile(r"^images/size/[^/]+/(?:format/[^/]+/)?")


def norm(path):
    path = VARIANT_RE.sub("images/", path)
    return requests.utils.unquote(path).rstrip(".,;")


def refs_in(obj):
    """Todas las rutas de /content/ que aparecen en cualquier campo."""
    text = re.sub(r"\\+/", "/", json.dumps(obj, ensure_ascii=False))
    return {norm(m) for m in REF_RE.findall(text)}


def get_all(resource, params=""):
    items, page = [], 1
    while True:
        r = ghost_api.request(
            "GET", f"/ghost/api/admin/{resource}/?limit=100&page={page}{params}"
        )
        r.raise_for_status()
        data = r.json()
        items.extend(data[resource])
        nxt = data.get("meta", {}).get("pagination", {}).get("next")
        if not nxt:
            return items
        page = nxt


def size_of(path):
    try:
        r = requests.head(f"{SITE}/content/{path}", timeout=30, allow_redirects=True)
        if r.status_code == 200:
            return int(r.headers.get("content-length", 0))
        return None
    except requests.RequestException:
        return None


def sizes(paths):
    paths = sorted(paths)
    with ThreadPoolExecutor(max_workers=8) as ex:
        return dict(zip(paths, ex.map(size_of, paths)))


def mb(n):
    return f"{(n or 0) / 1_048_576:.1f} MB"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--inventory", action="append",
                    help="Lista de archivos del volumen (ruta<TAB>bytes); se puede repetir")
    ap.add_argument("--out", default="space_audit.json")
    args = ap.parse_args()

    fmt = "&formats=html,lexical"
    posts = get_all("posts", fmt + "&filter=status:[draft,scheduled,published]")
    pages = get_all("pages", fmt + "&filter=status:[draft,scheduled,published]")
    tags = get_all("tags", "&filter=visibility:[public,internal]")
    users = get_all("users")
    r = ghost_api.request("GET", "/ghost/api/admin/settings/")
    r.raise_for_status()
    settings = r.json()

    used_by = defaultdict(set)  # archivo -> {ids de quien lo usa}
    live = set()  # archivos que usa algo publicado o estructural
    for item in posts + pages:
        refs = refs_in(item)
        for f in refs:
            used_by[f].add(item["id"])
        if item["status"] == "published":
            live |= refs
    for extra in [settings, tags, users]:
        live |= refs_in(extra)

    now = datetime.now(timezone.utc)
    drafts = []
    for item in posts + pages:
        if item["status"] == "published":
            continue
        refs = refs_in(item)
        only_here = {f for f in refs if f not in live}
        drafts.append({
            "id": item["id"],
            "type": "page" if item in pages else "post",
            "status": item["status"],
            "title": item.get("title") or "(sin título)",
            "created_at": item.get("created_at"),
            "updated_at": item.get("updated_at"),
            "age_days": (now - datetime.fromisoformat(
                item["updated_at"].replace("Z", "+00:00"))).days,
            "admin_url": f"{SITE}/ghost/#/editor/{'page' if item in pages else 'post'}/{item['id']}",
            "files": sorted(refs),
            "files_only_in_drafts": sorted(only_here),
        })

    draft_only = {f for d in drafts for f in d["files_only_in_drafts"]}

    orphans = []
    inventory = []
    if args.inventory:
        known = {}
        for inv in args.inventory:
            with open(inv, encoding="utf-8") as fh:
                for line in fh:
                    parts = line.strip().split("\t")
                    if not parts[0]:
                        continue
                    path = norm(parts[0].lstrip("/"))
                    if path.startswith("images/size/"):
                        continue
                    inventory.append(path)
                    if len(parts) > 1 and parts[1].isdigit():
                        known[path] = int(parts[1])
        orphans = sorted(p for p in inventory if p not in used_by and p not in live)

    known = known if args.inventory else {}
    sz = sizes((draft_only | set(orphans)) - set(known))
    sz.update(known)

    for d in drafts:
        d["bytes_freed"] = sum(sz.get(f) or 0 for f in d["files_only_in_drafts"])
    drafts.sort(key=lambda d: (-d["bytes_freed"], -d["age_days"]))

    report = {
        "generated_at": now.isoformat(),
        "counts": {
            "posts": len(posts), "pages": len(pages),
            "published": sum(1 for i in posts + pages if i["status"] == "published"),
            "drafts_or_scheduled": len(drafts),
            "files_referenced": len(used_by) + len(live - set(used_by)),
            "inventory_files": len(inventory),
            "orphans": len(orphans),
        },
        "drafts": drafts,
        "orphans": [{"path": p, "bytes": sz.get(p)} for p in orphans],
    }
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=1)

    out = []
    c = report["counts"]
    out.append("# Auditoría de espacio de kynari.io (en seco)\n")
    out.append(f"- Publicados: {c['published']} · Borradores/programados: {c['drafts_or_scheduled']}")
    total_drafts = sum(d["bytes_freed"] for d in drafts)
    out.append(f"- Archivos que solo usan borradores: {len(draft_only)} ({mb(total_drafts)}, sin contar variantes de tamaño)")
    if args.inventory:
        total_orph = sum(sz.get(p) or 0 for p in orphans)
        out.append(f"- Archivos sin ningún uso (de {len(inventory)} en el inventario): {len(orphans)} ({mb(total_orph)})")
    out.append("\n## Borradores y programados\n")
    out.append("| Estado | Título | Días sin tocar | Archivos propios | Liberaría |")
    out.append("|---|---|---|---|---|")
    for d in drafts:
        t = d["title"].replace("|", "/")[:80]
        out.append(f"| {d['status']} | [{t}]({d['admin_url']}) | {d['age_days']} | {len(d['files_only_in_drafts'])} | {mb(d['bytes_freed'])} |")
    if args.inventory:
        out.append("\n## Archivos sin uso (de mayor a menor)\n")
        out.append("| Archivo | Tamaño |")
        out.append("|---|---|")
        for o in sorted(report["orphans"], key=lambda o: -(o["bytes"] or 0)):
            out.append(f"| `{o['path']}` | {mb(o['bytes'])} |")
    md = "\n".join(out) + "\n"
    print(md)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
