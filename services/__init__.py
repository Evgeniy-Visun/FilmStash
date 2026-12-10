"""
FilmStash Bot - service layer.

Encapsulates every external dependency (TMDB, Supabase) behind plain Python
functions. Callers import from the concrete modules
(``services.tmdb_client`` / ``services.supabase_client``); this package only
re-exports the public surface for convenience. It must never import from
``handlers`` (that would create a circular import).
"""

from __future__ import annotations

from services.supabase_client import (
    DuplicateMovieError,
    SchemaOutdatedError,
    db_delete_movies_by_tmdb_id,
    db_delete_untracked_movies_by_title,
    db_find_movies,
    db_insert_movie,
    db_list_movies,
    db_list_untracked_movies,
    db_set_movie_identity,
)
from services.tmdb_client import (
    ExternalServiceError,
    MovieNotFoundError,
    fetch_movie_by_id,
    is_unambiguous,
    resolve_movie_matches,
    search_movie_candidates,
)

__all__ = [
    "DuplicateMovieError",
    "ExternalServiceError",
    "MovieNotFoundError",
    "SchemaOutdatedError",
    "db_delete_movies_by_tmdb_id",
    "db_delete_untracked_movies_by_title",
    "db_find_movies",
    "db_insert_movie",
    "db_list_movies",
    "db_list_untracked_movies",
    "db_set_movie_identity",
    "fetch_movie_by_id",
    "is_unambiguous",
    "resolve_movie_matches",
    "search_movie_candidates",
]
