"""Calculate the QuickXorHash of a given input.

The hash is a 160 bit state. Byte i of the input is XORed into it at bit
11 * i % 160, wrapping around at the end, and the digest is the state with the
input length XORed into its last 8 bytes.
"""

from __future__ import annotations

import base64

import numpy as np

WIDTH_IN_BITS = 160
SHIFT = 11
MASK = (1 << WIDTH_IN_BITS) - 1

# Bytes that are WIDTH_IN_BITS apart end up at the same bit, so the input can be
# reduced to one row of that length. Longer rows are faster to reduce with numpy.
ROW_SIZE = 32 * WIDTH_IN_BITS

# The position in a reduced row that belongs to each bit of the state. Every 8th
# bit comes first, so 20 consecutive bytes don't overlap in the state.
LANE_ORDER = (
    np.argsort(np.arange(WIDTH_IN_BITS) * SHIFT % WIDTH_IN_BITS)
    .reshape(-1, 8)
    .T.ravel()
)


def _rotate_left(value: int, bits: int) -> int:
    """Rotate a 160 bit value."""
    return ((value << bits) | (value >> (WIDTH_IN_BITS - bits))) & MASK


def _reduce(content: np.ndarray, row_size: int) -> np.ndarray:
    """XOR all rows of the content into one."""
    result: np.ndarray = np.bitwise_xor.reduce(content.reshape(-1, row_size), axis=0)
    return result


class QuickXorHash:
    """QuickXorHash implementation."""

    digest_size = WIDTH_IN_BITS // 8

    def __init__(self) -> None:
        self._state = 0
        self._length = 0

    def update(self, data: bytes | bytearray | memoryview) -> None:
        """Update the hash with the given data."""
        if not data:
            return

        content = np.frombuffer(data, dtype=np.uint8)
        rows_end = content.size - content.size % ROW_SIZE
        lanes_end = content.size - content.size % WIDTH_IN_BITS

        lanes = np.zeros(WIDTH_IN_BITS, dtype=np.uint8)
        lanes[: content.size - lanes_end] = content[lanes_end:]
        if lanes_end > rows_end:
            lanes ^= _reduce(content[rows_end:lanes_end], WIDTH_IN_BITS)
        if rows_end:
            lanes ^= _reduce(_reduce(content[:rows_end], ROW_SIZE), WIDTH_IN_BITS)

        ordered = lanes[LANE_ORDER].tobytes()
        value = 0
        for bit in range(8):
            group = ordered[bit * self.digest_size : (bit + 1) * self.digest_size]
            value ^= _rotate_left(int.from_bytes(group, "little"), bit)

        self._state ^= _rotate_left(value, SHIFT * self._length % WIDTH_IN_BITS)
        self._length += content.size

    def digest(self) -> bytes:
        """Get the digest of the hash."""
        length = self._length << (WIDTH_IN_BITS - 64)
        return (self._state ^ length).to_bytes(self.digest_size, "little")

    def hexdigest(self) -> str:
        """Get the hexdigest of the hash."""
        return self.digest().hex()

    def base64(self) -> str:
        """Get the base64 digest of the hash."""
        return base64.b64encode(self.digest()).decode("utf-8")
