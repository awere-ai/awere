"""Bound the work of reading the package tars of one experiment inventory."""

import re
import tarfile
from dataclasses import dataclass, field

from .experiment_archive import MAX_MEMBERS
from .wire import TooLarge, max_decoded_bytes, require, size_refusal


@dataclass
class TarBudget:
    """Remaining engineering allowances, shared by every component and part."""

    remaining: int = field(default_factory=max_decoded_bytes.get)
    entries: int = MAX_MEMBERS
    metadata: int = 256 << 20
    depth: int = 200
    extension_size: int = 1 << 20
    extension_chain: int = 16

    def charge(self, size, what):
        self.remaining -= size
        if self.remaining < 0:
            raise size_refusal(what)

    def charge_metadata(self, size):
        self.metadata -= size
        if self.metadata < 0:
            raise TooLarge("export_too_large: tar metadata limit exceeded")

    def member(self, info, length):
        if not getattr(info, "checked", False):
            raise RuntimeError("this Python's tarfile bypassed the header limits")
        require(not info.issparse(), "sparse tar member")
        require(0 <= info.size <= length, "invalid tar member size")
        if info.name.count("/") >= self.depth:
            raise TooLarge("export_too_large: tar path depth exceeded")
        self.charge_metadata(len(info.name.encode("utf-8")))


def check_pax(stream, size):
    """Reject sparse maps before tarfile reads any sparse member body."""
    offset = stream.tell()
    padded = (size + 511) // 512 * 512
    data = stream.read(padded)
    stream.seek(offset)
    require(len(data) == padded, "truncated PAX header")
    if b" GNU.sparse." not in data:
        return
    pattern = re.compile(rb"([0-9]+) ([^=]+)=")
    pos = 0
    while match := pattern.match(data, pos):
        require(not match[2].startswith(b"GNU.sparse."), "sparse tar member")
        end = pos + int(match[1])
        require(
            match.end() < end <= len(data) and data[end - 1] == 10, "invalid PAX record"
        )
        pos = end


def headers(budget, stream):
    # TarInfo processes PAX and GNU records recursively, before iteration sees
    # a file. Check their declared sizes before tarfile reads the bodies.
    pax = (tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.SOLARIS_XHDTYPE)
    extensions = (*pax, tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK)

    class Header(tarfile.TarInfo):
        chain = 0
        inherited = 0

        # tarfile reads every header through `_frombuf` where it has one (3.13,
        # and 3.12 with later security patches) and through `frombuf` before that.
        @classmethod
        def frombuf(cls, buf, encoding, errors):
            info = super().frombuf(buf, encoding, errors)
            return info if hasattr(tarfile.TarInfo, "_frombuf") else cls.check(info)

        @classmethod
        def _frombuf(cls, *args, **kwargs):
            info = super()._frombuf(*args, **kwargs)  # ty: ignore[unresolved-attribute]
            return cls.check(info)

        @classmethod
        def check(cls, info):
            info.checked = True
            budget.entries -= 1
            if budget.entries < 0:
                raise TooLarge("export_too_large: tar member count exceeded")
            require(info.size >= 0, "negative tar member size")
            require(info.type != tarfile.GNUTYPE_SPARSE, "sparse tar member")
            # Global PAX attributes are copied for subsequent entries.
            budget.charge_metadata(cls.inherited)
            if info.type in extensions:
                cls.chain += 1
                if (
                    cls.chain > budget.extension_chain
                    or info.size > budget.extension_size
                ):
                    raise TooLarge("export_too_large: tar extension limit exceeded")
                budget.charge_metadata(info.size)
                if info.type in pax:
                    check_pax(stream, info.size)
                if info.type == tarfile.XGLTYPE:
                    cls.inherited += info.size
            else:
                cls.chain = 0
            return info

    return Header
