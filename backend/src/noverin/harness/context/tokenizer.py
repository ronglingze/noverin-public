"""Offline token accounting using the o200k_base vocabulary from OpenAI tiktoken."""
from __future__ import annotations

from base64 import b64decode
from functools import cache
from gzip import GzipFile
from importlib.resources import files

from tiktoken import Encoding

# The o200k_base pre-tokenization pattern is from tiktoken_ext.openai_public.
_PATTERN = "|".join((
    r"[^\r\n\p{L}\p{N}]?[\p{Lu}\p{Lt}\p{Lm}\p{Lo}\p{M}]*[\p{Ll}\p{Lm}\p{Lo}\p{M}]+(?i:'s|'t|'re|'ve|'m|'ll|'d)?",
    r"[^\r\n\p{L}\p{N}]?[\p{Lu}\p{Lt}\p{Lm}\p{Lo}\p{M}]+[\p{Ll}\p{Lm}\p{Lo}\p{M}]*(?i:'s|'t|'re|'ve|'m|'ll|'d)?",
    r"\p{N}{1,3}",
    r" ?[^\s\p{L}\p{N}]+[\r\n/]*",
    r"\s*[\r\n]+",
    r"\s+(?!\S)",
    r"\s+",
))


@cache
def default_encoding() -> Encoding:
    asset = files(__package__).joinpath("token_data", "o200k_base.tiktoken.gz")
    with asset.open("rb") as raw, GzipFile(fileobj=raw) as vocabulary:
        ranks = {b64decode(token): int(rank) for token, rank in map(bytes.split, vocabulary)}
    return Encoding(
        "o200k_base",
        pat_str=_PATTERN,
        mergeable_ranks=ranks,
        special_tokens={"<|endoftext|>": 199999, "<|endofprompt|>": 200018},
    )
