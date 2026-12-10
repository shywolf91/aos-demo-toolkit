"""Pure-Python port of ENet's adaptive order-2 PPM range coder (ENet 1.3.17
``compress.c``), the compressor every AoS 0.75/0.76 server and client turns on
with ``enet_host_compress_with_range_coder``.

The model is rebuilt for every datagram, so the coder has no state between
calls. Context exclusion is off, as in upstream. All arithmetic mirrors the C
types: ``uint32`` coder registers, ``uint16`` symbol fields and locals.

``decompress`` returns ``None`` where the C function returns 0 (corrupt input
or output over ``limit``); ``compress`` returns ``None`` when the output would
not fit in ``limit`` (the caller then sends the datagram uncompressed).
"""
from __future__ import annotations

__all__ = ["compress", "decompress"]

_TOP = 1 << 24
_BOTTOM = 1 << 16
_M32 = 0xFFFFFFFF

_SYMBOL_DELTA = 3
_SYMBOL_MINIMUM = 1
_ESCAPE_MINIMUM = 1
_SUBCONTEXT_ORDER = 2
_SUBCONTEXT_SYMBOL_DELTA = 2
_SUBCONTEXT_ESCAPE_DELTA = 5

_MAX_SYMBOLS = 4096
_RESET_AT = _MAX_SYMBOLS - _SUBCONTEXT_ORDER


class _Model:
    """The symbol table as parallel lists. ``left``/``right``/``symbols`` hold
    absolute indexes (0 = none; index 0 is always the root, never a child)."""

    __slots__ = ("value", "count", "under", "left", "right", "symbols",
                 "escapes", "total", "parent", "next")

    def __init__(self) -> None:
        n = _MAX_SYMBOLS
        self.value = [0] * n
        self.count = [0] * n
        self.under = [0] * n
        self.left = [0] * n
        self.right = [0] * n
        self.symbols = [0] * n
        self.escapes = [0] * n
        self.total = [0] * n
        self.parent = [0] * n
        self.next = 0

    def create(self, value: int, count: int) -> int:
        i = self.next
        self.next = i + 1
        self.value[i] = value & 0xFF
        self.count[i] = count
        self.under[i] = count
        self.left[i] = 0
        self.right[i] = 0
        self.symbols[i] = 0
        self.escapes[i] = 0
        self.total[i] = 0
        self.parent[i] = 0
        return i

    def reset_root(self) -> None:
        self.next = 0
        root = self.create(0, 0)
        self.escapes[root] = _ESCAPE_MINIMUM
        self.total[root] = _ESCAPE_MINIMUM + 256 * _SYMBOL_MINIMUM
        self.symbols[root] = 0

    def _rescale_tree(self, i: int) -> int:
        count, under, left, right = self.count, self.under, self.left, self.right
        total = 0
        while True:
            c = count[i]
            c -= c >> 1
            count[i] = c
            u = c
            if left[i]:
                u += self._rescale_tree(left[i])
            under[i] = u & 0xFFFF
            total += u
            if not right[i]:
                break
            i = right[i]
        return total & 0xFFFF

    def rescale(self, ctx: int, minimum: int) -> None:
        t = self._rescale_tree(self.symbols[ctx]) if self.symbols[ctx] else 0
        e = self.escapes[ctx]
        e -= e >> 1
        self.escapes[ctx] = e
        self.total[ctx] = (t + e + 256 * minimum) & 0xFFFF

    def encode_in(self, ctx: int, value: int, update: int, minimum: int) -> tuple[int, int, int]:
        """ENET_CONTEXT_ENCODE: find or add ``value`` in context ``ctx``.
        Returns (symbol, under, count); count == 0 means "escape"."""
        V, C, U, L, R = self.value, self.count, self.under, self.left, self.right
        under = value * minimum
        count = minimum
        node = self.symbols[ctx]
        if not node:
            sym = self.create(value, update)
            self.symbols[ctx] = sym
            return sym, under, count
        while True:
            nv = V[node]
            if value < nv:
                U[node] += update
                if L[node]:
                    node = L[node]
                    continue
                sym = self.create(value, update)
                L[node] = sym
                return sym, under, count
            if value > nv:
                under += U[node]
                if R[node]:
                    node = R[node]
                    continue
                sym = self.create(value, update)
                R[node] = sym
                return sym, under, count
            count += C[node]
            under += U[node] - C[node]
            U[node] += update
            C[node] += update
            return node, under, count


def decompress(data: bytes, limit: int = 4096) -> bytes | None:
    """Decode one ENet datagram body. ``limit`` caps the output size."""
    n = len(data)
    if n <= 0:
        return None
    m = _Model()
    m.reset_root()
    V, C, U, L, R = m.value, m.count, m.under, m.left, m.right
    S, E, T, P = m.symbols, m.escapes, m.total, m.parent

    pos = 0
    low = 0
    code = 0
    rng = _M32
    for shift in (24, 16, 8, 0):
        if pos < n:
            code |= data[pos] << shift
            pos += 1

    out = bytearray()
    predicted = 0
    order = 0

    while True:
        # --- try the order-1/2 subcontexts, from most specific towards root
        sub = predicted
        symbol = -1
        value = 0
        while sub != 0:
            esc = E[sub]
            if esc <= 0:
                sub = P[sub]
                continue
            total = T[sub]
            if esc >= total:
                sub = P[sub]
                continue
            rng //= total
            cv = ((code - low) & _M32) // rng
            if cv < esc:
                # escape: decode (0, esc, total) and fall back to the parent
                rng = (rng * esc) & _M32
                while True:
                    if (low ^ ((low + rng) & _M32)) >= _TOP:
                        if rng >= _BOTTOM:
                            break
                        rng = (-low) & (_BOTTOM - 1)
                    code = (code << 8) & _M32
                    if pos < n:
                        code |= data[pos]
                        pos += 1
                    rng = (rng << 8) & _M32
                    low = (low << 8) & _M32
                sub = P[sub]
                continue
            cv = (cv - esc) & 0xFFFF
            # ENET_CONTEXT_TRY_DECODE (minimum 0, update SUBCONTEXT_SYMBOL_DELTA)
            node = S[sub]
            if not node:
                return None
            under = 0
            count = 0
            while True:
                after = (under + U[node]) & 0xFFFF
                before = C[node]
                if cv >= after:
                    under = (under + U[node]) & 0xFFFF
                    if R[node]:
                        node = R[node]
                        continue
                    return None
                if cv < ((after - before) & 0xFFFF):
                    U[node] += _SUBCONTEXT_SYMBOL_DELTA
                    if L[node]:
                        node = L[node]
                        continue
                    return None
                value = V[node]
                count = C[node]
                under = (after - before) & 0xFFFF
                U[node] += _SUBCONTEXT_SYMBOL_DELTA
                C[node] += _SUBCONTEXT_SYMBOL_DELTA
                symbol = node
                break
            # decode (esc + under, count, total)
            low = (low + ((esc + under) & 0xFFFF) * rng) & _M32
            rng = (rng * count) & _M32
            while True:
                if (low ^ ((low + rng) & _M32)) >= _TOP:
                    if rng >= _BOTTOM:
                        break
                    rng = (-low) & (_BOTTOM - 1)
                code = (code << 8) & _M32
                if pos < n:
                    code |= data[pos]
                    pos += 1
                rng = (rng << 8) & _M32
                low = (low << 8) & _M32
            T[sub] += _SUBCONTEXT_SYMBOL_DELTA
            if count > 0xFF - 2 * _SUBCONTEXT_SYMBOL_DELTA or T[sub] > _BOTTOM - 0x100:
                m.rescale(sub, 0)
            break

        if symbol < 0:
            # --- order-0 root context
            sub = 0
            total = T[0]
            rng //= total
            cv = ((code - low) & _M32) // rng
            esc = E[0]
            if cv < esc:
                break                       # end of stream
            cv = (cv - esc) & 0xFFFF
            under = 0
            count = _SYMBOL_MINIMUM
            node = S[0]
            if not node:
                value = cv & 0xFF
                under = cv
                symbol = m.create(value, _SYMBOL_DELTA)
                S[0] = symbol
            else:
                while True:
                    after = (under + U[node] + (V[node] + 1) * _SYMBOL_MINIMUM) & 0xFFFF
                    before = C[node] + _SYMBOL_MINIMUM
                    if cv >= after:
                        under = (under + U[node]) & 0xFFFF
                        if R[node]:
                            node = R[node]
                            continue
                        value = (V[node] + 1 + (cv - after)) & 0xFF
                        under = cv
                        symbol = m.create(value, _SYMBOL_DELTA)
                        R[node] = symbol
                    elif cv < ((after - before) & 0xFFFF):
                        U[node] += _SYMBOL_DELTA
                        if L[node]:
                            node = L[node]
                            continue
                        value = (V[node] - 1 - (after - before - cv - 1)) & 0xFF
                        under = cv
                        symbol = m.create(value, _SYMBOL_DELTA)
                        L[node] = symbol
                    else:
                        value = V[node]
                        count += C[node]
                        under = (after - before) & 0xFFFF
                        U[node] += _SYMBOL_DELTA
                        C[node] += _SYMBOL_DELTA
                        symbol = node
                    break
            low = (low + ((esc + under) & 0xFFFF) * rng) & _M32
            rng = (rng * count) & _M32
            while True:
                if (low ^ ((low + rng) & _M32)) >= _TOP:
                    if rng >= _BOTTOM:
                        break
                    rng = (-low) & (_BOTTOM - 1)
                code = (code << 8) & _M32
                if pos < n:
                    code |= data[pos]
                    pos += 1
                rng = (rng << 8) & _M32
                low = (low << 8) & _M32
            T[0] += _SYMBOL_DELTA
            if count > 0xFF - 2 * _SYMBOL_DELTA + _SYMBOL_MINIMUM or T[0] > _BOTTOM - 0x100:
                m.rescale(0, _SYMBOL_MINIMUM)

        # --- patchContexts: add the symbol to every context we escaped from
        bottom = symbol
        parent_of = -1                      # -1 = the `predicted` variable
        patch = predicted
        while patch != sub:
            sym, _u, cnt = m.encode_in(patch, value, _SUBCONTEXT_SYMBOL_DELTA, 0)
            if parent_of < 0:
                predicted = sym
            else:
                P[parent_of] = sym
            parent_of = sym
            if cnt <= 0:
                E[patch] += _SUBCONTEXT_ESCAPE_DELTA
                T[patch] += _SUBCONTEXT_ESCAPE_DELTA
            T[patch] += _SUBCONTEXT_SYMBOL_DELTA
            if cnt > 0xFF - 2 * _SUBCONTEXT_SYMBOL_DELTA or T[patch] > _BOTTOM - 0x100:
                m.rescale(patch, 0)
            patch = P[patch]
        if parent_of < 0:
            predicted = bottom
        else:
            P[parent_of] = bottom

        if len(out) >= limit:
            return None
        out.append(value)

        if order >= _SUBCONTEXT_ORDER:
            predicted = P[predicted]
        else:
            order += 1
        if m.next >= _RESET_AT:
            m.reset_root()
            predicted = 0
            order = 0

    return bytes(out)


def compress(data: bytes, limit: int | None = None) -> bytes | None:
    """Encode ``data`` as ENet would. Returns None if the result would exceed
    ``limit`` bytes (default: ``len(data)``, like ENet's send path)."""
    if not data:
        return None
    if limit is None:
        limit = len(data)
    m = _Model()
    m.reset_root()
    E, T, P = m.escapes, m.total, m.parent
    out = bytearray()
    low = 0
    rng = _M32
    predicted = 0
    order = 0

    def encode(under: int, count: int, total: int) -> bool:
        nonlocal low, rng
        rng //= total
        low = (low + under * rng) & _M32
        rng = (rng * count) & _M32
        while True:
            if (low ^ ((low + rng) & _M32)) >= _TOP:
                if rng >= _BOTTOM:
                    return True
                rng = (-low) & (_BOTTOM - 1)
            if len(out) >= limit:
                return False
            out.append(low >> 24)
            rng = (rng << 8) & _M32
            low = (low << 8) & _M32

    for value in data:
        parent_of = -1
        sub = predicted
        done = False
        while sub != 0:
            sym, under, count = m.encode_in(sub, value, _SUBCONTEXT_SYMBOL_DELTA, 0)
            if parent_of < 0:
                predicted = sym
            else:
                P[parent_of] = sym
            parent_of = sym
            total = T[sub]
            if count > 0:
                if not encode((E[sub] + under) & 0xFFFF, count, total):
                    return None
            else:
                if 0 < E[sub] < total:
                    if not encode(0, E[sub], total):
                        return None
                E[sub] += _SUBCONTEXT_ESCAPE_DELTA
                T[sub] += _SUBCONTEXT_ESCAPE_DELTA
            T[sub] += _SUBCONTEXT_SYMBOL_DELTA
            if count > 0xFF - 2 * _SUBCONTEXT_SYMBOL_DELTA or T[sub] > _BOTTOM - 0x100:
                m.rescale(sub, 0)
            if count > 0:
                done = True
                break
            sub = P[sub]
        if not done:
            sym, under, count = m.encode_in(0, value, _SYMBOL_DELTA, _SYMBOL_MINIMUM)
            if parent_of < 0:
                predicted = sym
            else:
                P[parent_of] = sym
            total = T[0]
            if not encode((E[0] + under) & 0xFFFF, count, total):
                return None
            T[0] += _SYMBOL_DELTA
            if count > 0xFF - 2 * _SYMBOL_DELTA + _SYMBOL_MINIMUM or T[0] > _BOTTOM - 0x100:
                m.rescale(0, _SYMBOL_MINIMUM)
        if order >= _SUBCONTEXT_ORDER:
            predicted = P[predicted]
        else:
            order += 1
        if m.next >= _RESET_AT:
            m.reset_root()
            predicted = 0
            order = 0

    while low:
        if len(out) >= limit:
            return None
        out.append(low >> 24)
        low = (low << 8) & _M32
    return bytes(out)
