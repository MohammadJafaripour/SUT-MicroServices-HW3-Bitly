"""URL Shortener and Analytics service.

A Bitly-style URL shortener built with Clean Architecture and CQRS:
- Write operations target a Write_DB (authoritative link state).
- Read operations target a Read_DB (optimized for redirect lookups and analytics).
- LinkClicked events flow through an in-process event bus to a Projector that
  updates the Read_DB asynchronously.
"""

__version__ = "0.1.0"
