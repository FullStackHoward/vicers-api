"""
JSON bodies from strangers.

DRF's own parser reads a body of any size, in whatever encoding the request names.
Both let a small request cost the server a lot, so the endpoints anyone can reach use
this one instead: UTF-8 always, up to a fixed size.
"""

import io

from rest_framework import exceptions, status
from rest_framework.parsers import JSONParser


class TooLarge(exceptions.APIException):
    status_code = status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
    default_detail = 'That request was too large.'
    default_code = 'too_large'


class LimitedJSONParser(JSONParser):
    max_bytes = 256 * 1024

    def parse(self, stream, media_type=None, parser_context=None):
        body = stream.read(self.max_bytes + 1)
        if len(body) > self.max_bytes:
            raise TooLarge()
        try:
            return super().parse(io.BytesIO(body), media_type, {**(parser_context or {}), 'encoding': 'utf-8'})
        except RecursionError:
            raise exceptions.ParseError('JSON parse error - nested too deeply')
