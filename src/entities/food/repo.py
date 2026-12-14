"""Data-access for foods + their nutrients.
Data-access voor foods en hun nutriënten.

Lookups by name (FTS + trigram fallback), by vector (semantic similarity),
and by nevo_code (single product with full nutrient list)."""
from typing import Literal

import numpy as np
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from .models import FoodDetail, FoodSummary, FoodVectorHit, NutrientValue

Lang = Literal["nl", "en"]

_LANG_TO_TS = {"nl": "dutch", "en": "english"}


async def search(
    pool: AsyncConnectionPool,
    q: str,
    lang: Lang,
    limit: int,
) -> list[FoodSummary]:
    """Full-text search; falls back to trigram similarity if FTS finds nothing."""
    search_col = "search_nl" if lang == "nl" else "search_en"
    name_col = "name_nl" if lang == "nl" else "name_en"
    ts_lang = _LANG_TO_TS[lang]

    fts_sql = f"""
        SELECT nevo_code, name_nl, name_en, food_group_nl, food_group_en
        FROM foods
        WHERE {search_col} @@ plainto_tsquery(%s, %s)
        ORDER BY ts_rank({search_col}, plainto_tsquery(%s, %s)) DESC
        LIMIT %s
    """
    trgm_sql = f"""
        SELECT nevo_code, name_nl, name_en, food_group_nl, food_group_en
        FROM foods
        WHERE similarity({name_col}, %s) > 0.2
        ORDER BY similarity({name_col}, %s) DESC
        LIMIT %s
    """

    async with pool.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(fts_sql, (ts_lang, q, ts_lang, q, limit))
            rows = await cur.fetchall()
            if not rows:
                await cur.execute(trgm_sql, (q, q, limit))
                rows = await cur.fetchall()
    return [FoodSummary(**r) for r in rows]


async def search_by_vector(
    pool: AsyncConnectionPool,
    query_vector: list[float],
    *,
    limit: int,
    min_similarity: float,
) -> list[FoodVectorHit]:
    """Cosine-similarity search via pgvector HNSW.

    Cosine-distance operator (`<=>`) returns 0 for identical vectors;
    similarity = 1 - distance.

    De similarity-drempel staat bewust buiten een MATERIALIZED CTE: pgvector
    1.0 zet HNSW iterative scans standaard aan, en een afstandsfilter in
    dezelfde WHERE laat de index dan doorscannen tot er `limit` treffers
    boven de drempel zijn. Zo pakt de index eerst de `limit` dichtstbijzijnde
    rijen en filteren we daarna.
    The similarity threshold sits outside a MATERIALIZED CTE: pgvector 1.0
    enables HNSW iterative scans by default, and a distance filter in the
    same WHERE makes the index keep scanning (see pgvector 1.0 upgrade notes).

    Vereist: foods.embedding gevuld door src/load_embeddings.py — rijen
    met NULL embedding worden via de partial-index outscope gelaten.
    """
    # pgvector's psycopg-adapter accepteert numpy arrays; plain lists worden
    # door psycopg als float[] doorgestuurd en de cast naar `vector` faalt.
    qv = np.asarray(query_vector, dtype=np.float32)

    sql = """
        WITH nearest AS MATERIALIZED (
            SELECT nevo_code, name_nl, name_en, food_group_nl, food_group_en,
                   embedding <=> %s AS distance
            FROM foods
            WHERE embedding IS NOT NULL
            ORDER BY distance
            LIMIT %s
        )
        SELECT nevo_code, name_nl, name_en, food_group_nl, food_group_en,
               1 - distance AS similarity
        FROM nearest
        WHERE 1 - distance >= %s
        ORDER BY distance
    """
    async with pool.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, (qv, limit, min_similarity))
            rows = await cur.fetchall()
    return [FoodVectorHit(**r) for r in rows]


async def get_detail(
    pool: AsyncConnectionPool,
    nevo_code: int,
) -> FoodDetail | None:
    """Fetch one food + all its nutrient rows. None if nevo_code doesn't exist."""
    food_sql = """
        SELECT nevo_code, name_nl, name_en, food_group_nl, food_group_en,
               quantity, synonyms, note
        FROM foods
        WHERE nevo_code = %s
    """
    nutrients_sql = """
        SELECT n.code, n.name_nl, n.name_en, n.group_nl, n.group_en, n.unit,
               fn.value_per_100::float8 AS value_per_100
        FROM food_nutrients fn
        JOIN nutrients n ON n.code = fn.nutrient_code
        WHERE fn.nevo_code = %s
        ORDER BY n.group_nl, n.name_nl
    """

    async with pool.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(food_sql, (nevo_code,))
            food = await cur.fetchone()
            if food is None:
                return None
            await cur.execute(nutrients_sql, (nevo_code,))
            nutrient_rows = await cur.fetchall()

    return FoodDetail(
        **food,
        nutrients=[NutrientValue(**r) for r in nutrient_rows],
    )
