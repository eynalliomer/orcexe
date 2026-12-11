# F4 research note: protocol facts

Each claim has a stable ID (`## C<n>`). A citation `[source: <id>]` names the file
`sources/<id>.md`; text in double quotes must appear verbatim in that file.
A sentence that starts with "Inference:" is the author's own reasoning, not a claim of a source.

## C1

JSON stands for JavaScript Object Notation: "JavaScript Object Notation (JSON) is a text format for the serialization of structured data." [source: rfc8259-s1]

## C2

A 404 response means the origin server did not find a current representation of the target resource, or will not disclose that one exists: "The 404 (Not Found) status code indicates that the origin server did not find a current representation for the target resource or is not willing to disclose that one exists." [source: rfc9110-s15]

## C3

A 201 response means at least one new resource was created: "The 201 (Created) status code indicates that the request has been fulfilled and has resulted in one or more new resources being created." [source: rfc9110-s15]

## C4

UTF-8 uses "sequences of 1 to 4 octets" for characters in the U+0000..U+10FFFF range. [source: rfc3629-s3]

## C5

Under RFC 1035, DNS messages carried over UDP are limited to 512 bytes, not counting the IP or UDP headers: "Messages carried by UDP are restricted to 512 bytes (not counting the IP or UDP headers)." [source: rfc1035-s4.2]

## C6

DNS uses server port 53 over TCP: "Messages sent over TCP connections use server port 53 (decimal)." [source: rfc1035-s4.2]

## C7

A secure WebSocket connection defaults to port 443: "By default, WebSocket protocol uses port 80 for regular WebSocket connections and port 443 for WebSocket connections tunneled over Transport Layer Security (TLS) [RFC2818]." [source: rfc6455-s3]

## C8

Base64 represents six bits per printable character: "A 65-character subset of US-ASCII is used, enabling 6 bits to be represented per printable character." [source: rfc4648-s4]

## C9

IPv6 addresses are 128 bits long: "IPv6 increases the IP address size from 32 bits to 128 bits". [source: rfc8200-s1]
