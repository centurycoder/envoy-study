#!/bin/sh
# Local lab material only. Private issuers are never mounted in a service.
set -eu
umask 077

case "$#:${1:-init}" in
  0:init|1:init) mode=init ;;
  1:rotate-public|1:rotate-workload-b) mode=$1 ;;
  *) printf 'Usage: sh fixtures/pki.sh [init|rotate-public|rotate-workload-b]\n' >&2; exit 2 ;;
esac

repo=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)
certs=$repo/.state/certs
issuers=$repo/.state/pki
public_sds=$certs/public-sds.yaml
workload_sds=$certs/app-b-sds.yaml
if [ ! -f "$public_sds" ] && [ "$mode" != init ]; then
  printf '%s\n' 'Run sh fixtures/pki.sh first.' >&2
  exit 1
fi

mkdir -p "$issuers" "$certs"
chmod 0755 "$certs"
scratch=$(mktemp -d "$issuers/.issue.XXXXXX")
sds_tmp=
cleanup() {
  if [ -n "$sds_tmp" ]; then rm -f "$sds_tmp"; fi
  rm -rf "$scratch"
}
trap cleanup 0
trap 'exit 1' HUP INT TERM

cat > "$scratch/openssl.cnf" <<'EOF'
[req]
distinguished_name = dn
[dn]
[root_ca]
basicConstraints = critical,CA:TRUE,pathlen:1
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
EOF

root_ca() (
  stem=$1
  openssl req -new -x509 -sha256 -newkey rsa:2048 -nodes -days 3650 \
    -config "$scratch/openssl.cnf" -extensions root_ca -subj "/CN=$2" \
    -keyout "$issuers/$stem.key" -out "$issuers/$stem.pem"
  install -m 0644 "$issuers/$stem.pem" "$certs/$stem.pem"
)

issue() (
  issuer=$1
  stem=$2
  subject=$3
  extensions=$4
  cert_mode=$5
  destination=$6
  serial=$(openssl rand -hex 16)
  openssl req -new -sha256 -newkey rsa:2048 -nodes \
    -config "$scratch/openssl.cnf" -subj "/CN=$subject" \
    -keyout "$scratch/$stem.key" -out "$scratch/$stem.csr"
  printf '[issued]\n%s\nsubjectKeyIdentifier = hash\nauthorityKeyIdentifier = keyid,issuer\n' "$extensions" > "$scratch/issued.cnf"
  openssl x509 -req -sha256 -days 365 -set_serial "0x$serial" \
    -CA "$issuers/$issuer.pem" -CAkey "$issuers/$issuer.key" \
    -in "$scratch/$stem.csr" -out "$scratch/$stem.pem" \
    -extfile "$scratch/issued.cnf" -extensions issued
  if [ "$issuer" = ingress-signing ]; then
    cat "$issuers/ingress-signing.pem" >> "$scratch/$stem.pem"
  fi
  install -m "$cert_mode" "$scratch/$stem.pem" "$destination/$stem.pem"
  install -m 0600 "$scratch/$stem.key" "$destination/$stem.key"
)

leaf() {
  issue "$1" "$2" "$3" "basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature,keyEncipherment
extendedKeyUsage = $4
subjectAltName = $5" 0644 "$certs"
}

publish_secret() {
  destination=$1
  sds_tmp=$(mktemp "$certs/.sds.XXXXXX")
  cat > "$sds_tmp" <<EOF
version_info: "$2"
resources:
- "@type": type.googleapis.com/envoy.extensions.transport_sockets.tls.v3.Secret
  name: $3
  tls_certificate:
    certificate_chain:
      filename: /certs/$4.pem
    private_key:
      filename: /certs/$4.key
EOF
  chmod 0644 "$sds_tmp"
  mv -f "$sds_tmp" "$destination"
  sds_tmp=
}

case "$mode" in
  rotate-public)
    version=$(openssl rand -hex 8)
    leaf ingress-signing "public-$version" public.lab.test serverAuth DNS:public.lab.test
    publish_secret "$public_sds" "$version" public-ingress "public-$version"
    printf 'Published public-ingress SDS version %s.\n' "$version"
    exit 0 ;;
  rotate-workload-b)
    version=$(openssl rand -hex 8)
    leaf workload-ca "app-b-$version" app-b serverAuth,clientAuth 'DNS:sidecar-b,URI:spiffe://lab.test/workload/app-b'
    publish_secret "$workload_sds" "$version" app-b-workload "app-b-$version"
    printf 'Published app-b-workload SDS version %s.\n' "$version"
    exit 0 ;;
esac

if [ -f "$public_sds" ]; then
  [ -f "$workload_sds" ] || publish_secret "$workload_sds" initial app-b-workload app-b
  printf '%s\n' 'Lab PKI already present in .state/certs.'
  exit 0
fi

root_ca ingress-ca 'Envoy lab ingress root'
issue ingress-ca ingress-signing 'Envoy lab ingress issuer' 'basicConstraints = critical,CA:TRUE,pathlen:0
keyUsage = critical,keyCertSign,cRLSign' 0600 "$issuers"
root_ca workload-ca 'Envoy lab workload root'
root_ca origin-ca 'Envoy lab origin root'
root_ca rogue-ca 'Envoy lab untrusted root'

leaf ingress-signing public public.lab.test serverAuth DNS:public.lab.test
leaf ingress-signing admin admin.lab.test serverAuth DNS:admin.lab.test
leaf ingress-signing wrong-server wrong.lab.test serverAuth DNS:wrong.lab.test
leaf ingress-signing ingress-client lab-admin clientAuth URI:spiffe://lab.test/operator/admin
leaf ingress-signing wrong-client lab-reader clientAuth URI:spiffe://lab.test/operator/reader
leaf rogue-ca rogue-client rogue-admin clientAuth URI:spiffe://lab.test/operator/admin
for workload in a b c; do
  leaf workload-ca "app-$workload" "app-$workload" serverAuth,clientAuth \
    "DNS:sidecar-$workload,URI:spiffe://lab.test/workload/app-$workload"
done
leaf origin-ca tls-a partner-a.test serverAuth DNS:partner-a.test
leaf origin-ca tls-b partner-b.test serverAuth DNS:partner-b.test
publish_secret "$workload_sds" initial app-b-workload app-b
publish_secret "$public_sds" initial public-ingress
printf '%s\n' 'Generated lab PKI in .state/certs; issuer keys are in .state/pki.'
