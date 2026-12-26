---
id: certificate-expiry
title: TLS certificate expired or about to expire
tags: tls, certificate, cert, expiry, expired, x509, handshake, https, cert-manager
---

# TLS certificate expired or about to expire

## When this applies

- Clients fail with `x509: certificate has expired` or TLS handshake errors.

## Steps

1. Check the certificate's notAfter date and the cert-manager Certificate status.
2. Trigger a renewal and confirm the new secret is issued.
3. Restart workloads that load the certificate only at startup.

## Cautions

- Check the whole chain: an expired intermediate looks the same from the client.
