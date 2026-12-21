# S1. Data model, canonical encoding and digests

The portable value model is independent of its byte encoding.

## 1.1 Portable values

A portable value is one of:

| Type | Domain |
|---|---|
| null | the single value `null` |
| boolean | `true`, `false` |
| integer | the integers from −2^63 to 2^64−1 inclusive |
| float | finite IEEE 754 binary64 values, including −0.0 |
| string | sequences of Unicode scalar values (no surrogate code points) |
| list | finite sequences of portable values |
| map | finite maps from strings to portable values, with unique keys |

## 1.2 Values beyond the data model

Decode `awere-json-1` to the portable values of §1.1 under §1.6. Refer to
binary content by object digest ([S7](S7-persistence.md)). A format
can define a string representation for a value outside the portable domains.

## 1.3 Equality

Two portable values are equal when they have the same type and:

- for numbers, the same integer or the same binary64 bit pattern;
- for strings, the same scalar sequence;
- for lists, equal elements in the same order;
- for maps, the same key set with equal values.

Implementations MUST preserve numeric types through encoding, decoding,
storage, transport and restoration. An integer such as `1` differs from
the float `1.0`. The sign bit distinguishes `-0.0` from `0.0`. A canonical
encoding gives identical bytes exactly when two portable values are equal.

## 1.4 Canonical encoding `awere-json-1`

`awere-json-1` is a JSON text (RFC 8259) encoded as UTF-8, with no byte order mark and no
whitespace outside strings. Each value is written as follows.

- **null, boolean:** `null`, `true`, `false`.
- **Integer:** its decimal digits, preceded by `-` when negative, with no leading zeros, no
    fraction and no exponent. Zero is `0`.
- **Float:** see 1.5. A float is always written with a `.` or an exponent, so it never looks like
    an integer.
- **String:** `"`, then each scalar value in order, then `"`. Escapes:

    - `"` becomes `\"`, and `\` becomes `\\`;
    - U+0008, U+0009, U+000A, U+000C and U+000D become `\b`, `\t`, `\n`, `\f` and `\r`;
    - every other scalar below U+0020 becomes `\u00` followed by two lowercase hexadecimal digits;
    - all other scalar values, including U+007F, U+2028 and non-ASCII characters, are written
        directly as UTF-8.

- **List:** `[`, the elements separated by `,`, `]`.
- **Map:** `{`, the members separated by `,`, `}`. Each member is the key as a string, `:`, and the
    value. Members are sorted by key in ascending order of Unicode scalar values. This order equals
    the byte order of the keys' UTF-8 encodings.

## 1.5 Float layout

Let `x` be a finite binary64 value.

1. **Zero.** `0.0` is written `0.0`, and `-0.0` is written `-0.0`.
2. **Digits.** Otherwise, let `d₁d₂…dₙ` (with `d₁ ≠ 0`) and the integer `k` be the shortest
    decimal digit string such that `0.d₁d₂…dₙ × 10^k`, read back with round-to-nearest-even, is
    exactly `|x|`. If several shortest strings qualify, take the one nearest to `|x|`. If two
    strings are equally near, take the one with an even last digit. Let `e = k − 1`, the
    exponent in scientific notation `d₁.d₂…dₙ × 10^e`.
3. **Sign.** If `x < 0`, the output starts with `-`.
4. **Fixed notation** when `−4 ≤ e < 16`:

    - if `e ≥ 0`: the first `e + 1` digits, padded on the right with zeros if `n < e + 1`, then
        `.`, then the remaining digits, or `0` if none remain;
    - if `e < 0`: `0.`, then `−e − 1` zeros, then all digits.

5. **Exponent notation** otherwise (`e < −4` or `e ≥ 16`): `d₁`; then, if `n > 1`, `.` and
    `d₂…dₙ`; then `e`; then `+` or `-`; then `|e|` in decimal with at least two digits.

Boundary examples include `0.0001`, `1e-05`, `1000000000000000.0`,
`1e+16` and the smallest positive subnormal, `5e-324`. See [the
vectors](vectors/canonical-awere-json-1.json) for other cases.

## 1.6 Decoding and encodings per format

A decoder for `awere-json-1`:

- MUST accept only UTF-8, and MUST refuse a leading byte order mark;
- MUST refuse duplicate map keys, the tokens `NaN`, `Infinity` and `-Infinity`,
    raw surrogate code points and unpaired surrogate escapes. Decode a valid escape pair
    to its Unicode scalar value;
- reads a number literal with no `.`, `e` or `E` as an integer, and MUST refuse it if it lies
    outside the integer range;
- reads every other number literal as a float, and MUST refuse it if it overflows to an
    infinity.

A **canonical check** decodes the bytes and re-encodes the result. The check passes only if the
re-encoded bytes are identical to the input. A reader that requires canonical bytes uses this
check. Because floats are rounded when they are decoded, a literal such as `9007199254740993.0`
fails the check.

The [format table](formats.md) specifies the encoding for each format
version. Determine the encoding from that format and version. Each format
states where canonical bytes are required and which bytes its digest covers.

## 1.7 Digests

A digest identifies exact bytes. Its text form is `sha256:` followed by the 64 lowercase
hexadecimal digits of the SHA-256 hash of those bytes.

- **Digest of stored bytes.** Verifying the digest of a stored object hashes the bytes as they
    are stored. The bytes are not re-encoded first.
- **Digest of a value.** When a format defines a digest over a value rather than over stored
    bytes (for example, the digest of a lock document), the digest is SHA-256 over the canonical
    encoding that the format version declares.

## 1.8 Test vectors

[`vectors/canonical-awere-json-1.json`](vectors/canonical-awere-json-1.json) contains:

- portable values, each with its expected bytes and SHA-256 digest;
- byte strings that a decoder must refuse;
- byte strings that decode but fail the canonical check.

The vector file describes its own layout at the top.
