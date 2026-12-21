"""Give products whose slug still says "kopya" (the admin's "Kopyala" left it
there) their code-and-name address, keeping the old one as a redirect.

Nine such products were live on 2026-12-21, two with a slug that names another
product ("mlz-107-4-kopya-tirtikli-nargile-masasi-gold-…" is "Nargile Maşası
96-2"). The new address is the one a new product gets (product_slug_base:
code, then name), or one picked by hand (OVERRIDES) where that would repeat
the code or a unit. One whose new address is another product's slug, another
proposal, or another product's redirect is skipped and listed.

    cd saas_backend
    .venv/bin/python scripts/fix_kopya_slugs.py            # dry run: prints, writes nothing
    .venv/bin/python scripts/fix_kopya_slugs.py --commit   # applies, one transaction

Commit mode records each old slug in slug_redirects (slug_redirects.moved), so
the old address keeps leading to its product (the storefront answers the
listed ones with one 301, lib/legacy/opencart RETIRED_PRODUCTS), and writes a
JSON report to scripts/migration_reports/. Idempotent: a second run finds
nothing to change.
"""

import argparse
import asyncio
import json
import re
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select

from app.core.database import async_session, engine
from app.core.slugs import PRODUCT_SLUG, RESERVED_ROOT_PATHS, product_slug_base
from app.models.catalog import Product, SlugRedirect
from app.services import slug_redirects

REPORTS = Path(__file__).resolve().parent / "migration_reports"
KOPYA = re.compile(r"(?:^|-)kopya\d*(?:-|$)")

# By product code: where the generated address would say the code twice.
OVERRIDES = {
    "KM-10-2-20-Kg": "km-10-2-coco-pearls-28-er-nargile-komuru-20-kg",
    "MLZ-96-2": "mlz-96-2-nargile-masasi",
}


async def run(commit: bool) -> dict:
    async with async_session() as db, db.begin():
        products = (
            await db.execute(select(Product.id, Product.base_code, Product.name, Product.slug, Product.deleted_at))
        ).all()
        redirects = dict(
            (await db.execute(select(SlugRedirect.old_slug, SlugRedirect.product_id).where(SlugRedirect.kind == "product"))).all()
        )
        live = {p.slug for p in products}

        changes, skipped = [], []
        proposed: set[str] = set()
        for p in sorted(products, key=lambda r: r.slug):
            if p.deleted_at is not None or not KOPYA.search(p.slug):
                continue
            new = OVERRIDES.get(p.base_code or "") or product_slug_base(p.name or "", p.base_code or "")
            reason = None
            if not PRODUCT_SLUG.match(new) or KOPYA.search(new):
                reason = f"“{new}” is not a valid address"
            elif new in RESERVED_ROOT_PATHS:
                reason = f"“{new}” is reserved"
            elif new in live or new in proposed:
                reason = f"“{new}” is taken"
            elif new in redirects and redirects[new] != p.id:
                reason = f"“{new}” redirects to another product"
            if reason:
                skipped.append({"code": p.base_code, "slug": p.slug, "proposed": new, "reason": reason})
                continue
            proposed.add(new)
            changes.append({"id": str(p.id), "code": p.base_code, "name": p.name, "old": p.slug, "new": new,
                            "by_hand": (p.base_code or "") in OVERRIDES})

        if commit and changes:
            for c in changes:
                product = await db.get(Product, c["id"])
                await slug_redirects.moved(db, "product", c["old"], c["new"], product_id=product.id)
                product.slug = c["new"]
        elif not commit:
            await db.rollback()

    await engine.dispose()
    return {"commit": commit, "at": datetime.now().isoformat(timespec="seconds"), "changes": changes, "skipped": skipped}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--commit", action="store_true", help="apply the changes (default: dry run, nothing written)")
    args = parser.parse_args()
    result = asyncio.run(run(args.commit))

    mode = "COMMIT" if args.commit else "DRY RUN — nothing written"
    print(f"{mode}: {len(result['changes'])} to change, {len(result['skipped'])} skipped\n")
    for c in result["changes"]:
        print(f"{c['code']} | {c['old']} -> {c['new']}{'   (seçilmiş)' if c['by_hand'] else ''}")
    for s in result["skipped"]:
        print(f"SKIPPED {s['code']} | {s['slug']} -> {s['proposed']}  ({s['reason']})")
    if args.commit:
        REPORTS.mkdir(exist_ok=True)
        path = REPORTS / f"fix_kopya_slugs_{result['at'].replace(':', '')}.json"
        path.write_text(json.dumps(result, ensure_ascii=False, indent=2))
        print(f"\nReport: {path}")


if __name__ == "__main__":
    main()
