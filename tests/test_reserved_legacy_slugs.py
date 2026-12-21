"""Every old address the storefront answers with a 301 (saas_frontend
src/lib/legacy/categories.ts) is reserved here, so no product, category or
brand can take it and be hidden behind the redirect."""

import re
from pathlib import Path

import pytest

from app.core.slugs import RESERVED_ROOT_PATHS

LEGACY = Path(__file__).resolve().parents[2] / "saas_frontend" / "src" / "lib" / "legacy" / "categories.ts"


def _keys(name: str) -> list[str]:
    src = LEGACY.read_text()
    start = src.index(f"export const {name}")
    body = src[start : src.index("};", start)]
    return re.findall(r'^\s*"?([a-z0-9.%-]+)"?:\s*"', body, re.M)


@pytest.mark.skipif(not LEGACY.exists(), reason="the storefront is not checked out beside the API")
@pytest.mark.parametrize("name", ["RETIRED_CATEGORIES", "LEGACY_PAGES"])
def test_storefront_redirects_are_reserved(name):
    keys = [k for k in _keys(name) if "%" not in k]  # "oduman%20nargile" is no slug
    assert len(keys) > 10
    assert [k for k in keys if k not in RESERVED_ROOT_PATHS] == []


def test_2026_12_21_addresses_reserved():
    for slug in ("nargile-luleleri", "nargile-tutunleri", "temizlik-malzemeleri", "sultan-aksesuarlar", "klasik-nargile", "uye-ol"):
        assert slug in RESERVED_ROOT_PATHS
