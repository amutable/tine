# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Signing credentials, and the ways an image can obtain them.

A private key and its certificate are one credential, so a signing role takes one key. Every producer
hands the signing tools a `SigningKeyInfo`, which is all a call site needs to know about a key. Material
in the build graph makes signing a function of declared inputs, and therefore cacheable; an external
PKCS#11 key (https://p11-glue.github.io/p11-glue/p11-kit/manual/remoting.html) does not.

Do not load image.bzl here: it consumes the provider, so that would close a load cycle.
"""

load("//box:defs.bzl", "box")
load("//project:defs.bzl", "project")

# Reads a certificate through the same OpenSSL provider the signing tools load the key with, so a
# token's certificate needs no second way to address it. Not on PATH, hence the full path.
_KEYUTIL = "/usr/lib/systemd/systemd-keyutil"

# Labels are percent-encoded into the URIs, so any character is safe in a label. A CKA_LABEL is UTF-8
# text, and a control character in a configured label is a mistake.
_LABEL_PATTERN = "^[^\\x00-\\x1f\\x7f]+$"

# A CKA_ID is binary, so it is configured as hex, one pair of digits per byte.
_ID_PATTERN = "^([0-9A-Fa-f]{2})+$"

# The characters RFC 3986 calls unreserved never need percent-encoding in a URI.
_UNRESERVED = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"

# Buck's Starlark has no "%02X" format.
_HEX = "0123456789ABCDEF"

# Prefix of a generated certificate's common name, before the generate_signing_key name=.
_GENERATED_CN_PREFIX = "tine.generated."

# Host paths are pasted into a PKCS#11 URI as pin-source= and into P11_KIT_SERVER_ADDRESS. Both are
# attribute lists, so a delimiter in a path truncates the value there, and '%' reads as an escape;
# ':' separates a systemd key source from its argument. All of them fail as a wrong path at signing
# time rather than as a bad path here, so reject them while the path is still named after its option.
_PATH_DELIMITERS = [":", ";", "?", "&", ",", "%"]

# PKCS#11 client (socket and PIN) sandbox mount.
_SIGNING_CONFIG_DIR = "/run/tine"

# What a key with no token configured requires, and nothing carries.
_UNCONFIGURED = "tine//image:no-signing-token-configured"

SigningKeyInfo = provider(
    doc = "A signing credential, as local PEM artifacts or external URIs",
    fields = {
        # Each a PEM artifact, or a URI when its own source is set
        "certificate": provider_field(Artifact | str),
        # OpenSSL sources in systemd's spelling, each None for material in the build graph.
        # Separate because a key in a token whose certificate is a file is the combination
        # that lets an image carry the certificate it verifies against.
        "certificate_source": provider_field(str | None, default = None),
        # Sandbox path of the file with the token PIN, None for a key that needs no PIN
        "pin_file": provider_field(str | None, default = None),
        # OpenSSL configuration that passes pin_file to pkcs11-provider, see merge_signing_access()
        "pin_file_openssl_config": provider_field(Artifact | None, default = None),
        "private_key": provider_field(Artifact | str),
        "private_key_source": provider_field(str | None, default = None),
        # Host → r/o sandbox paths for external signing
        "ro_binds": provider_field(dict[str, str], default = {}),
        # Additional sandbox environment for external signing
        "setenv": provider_field(dict[str, str], default = {}),
    },
)

def resolve_signing_key(dep: Dependency | None) -> SigningKeyInfo | None:
    """Read an optional signing key attribute, None meaning the role is unsigned."""
    return dep[SigningKeyInfo] if dep != None else None

def resolve_signing_certificate(dep: Dependency | None) -> Artifact | None:
    """Read the PEM certificate of an optional signing key attribute, None meaning the role is unsigned.

    A key held by a token has a URI, not a file, for a certificate, so this reads the file every key
    rule publishes as `[cert]`.
    """
    return dep[DefaultInfo].sub_targets["cert"][DefaultInfo].default_outputs[0] if dep != None else None

def signing_key_spec(key: SigningKeyInfo | None) -> dict[str, typing.Any] | None:
    """The key as one driver-spec object (ddi.py's KeySpec), None when unsigned."""
    if key == None:
        return None
    return {
        "certificate": key.certificate,
        "certificate_source": key.certificate_source,
        "private_key": key.private_key,
        "private_key_source": key.private_key_source,
    }

# The verity signing role, spelled once for every rule that produces a verity-signed artifact.
VERITY_KEY_ATTR = attrs.option(
    attrs.dep(providers = [SigningKeyInfo]),
    default = None,
    doc = "key signing the verity signature partition",
)

SigningAccess = record(
    # What the sandbox running the signing tool must be given.
    ro_binds = field(dict[str, str]),
    setenv = field(dict[str, str | Artifact]),
    # True when any key lives outside the build graph; the action is then non-hermetic.
    external = field(bool),
)

def merge_signing_access(keys: list[SigningKeyInfo | None]) -> SigningAccess:
    """Merge what one action's keys need from the host."""
    ro_binds = {}
    setenv = {}
    pin_files = {}
    external = False
    for key in keys:
        if key == None:
            continue
        # Bind destinations derive from the host path, so shared paths merge identically. The
        # environment can genuinely conflict: keys served over different sockets disagree on
        # P11_KIT_SERVER_ADDRESS, and one action reaches one server.
        ro_binds |= key.ro_binds
        for name, value in key.setenv.items():
            if setenv.get(name, value) != value:
                fail("signing: the keys disagree on {}: {!r} and {!r}".format(name, setenv[name], value))
            setenv[name] = value
        # Any of these makes the action depend on this host, and a key that needs a bind or a
        # variable without naming a source would otherwise keep the action cacheable and remotable.
        external = external or key.private_key_source != None or key.certificate_source != None
        external = external or bool(key.ro_binds or key.setenv)
        if key.pin_file != None:
            pin_files[key.pin_file] = key.pin_file_openssl_config

    # pkcs11-provider only reads the PIN from the key's URI for the first login. A key with
    # CKA_ALWAYS_AUTHENTICATE, such as the key in slot 9C of a YubiKey, requires another login before
    # every signature, and pkcs11-provider prompts for the PIN of that login. A build action has no
    # terminal, so the signature fails. pkcs11-provider reads the PIN of that login from the file that its
    # pkcs11-module-token-pin option names, and pkcs11-openssl.cnf sets that option to the PIN file.
    # The option applies to every token. When the keys of one action have different PIN files, one PIN
    # file would be tried on the token of another key, and every wrong PIN counts against the retry limit
    # of that token. The action then runs without the option.
    if len(pin_files) == 1:
        pin_file, config = pin_files.items()[0]
        setenv["OPENSSL_CONF"] = config
        setenv["TINE_PKCS11_PIN_FILE"] = pin_file
    return SigningAccess(ro_binds = ro_binds, setenv = setenv, external = external)

def external_signing_execution(signing_access: SigningAccess) -> dict[str, typing.Any]:
    """Execution policy for an action that signs with a key the build does not hold.

    The socket and the credential only exist on this host, so the action cannot run remotely, and its
    output is not a function of its declared inputs, so it must never reach a shared cache.
    """
    if not signing_access.external:
        return {}
    return {"allow_cache_upload": False, "local_only": True}

def key_source_arguments(key: SigningKeyInfo) -> list[str]:
    """systemd's spelling for material it must load through OpenSSL, empty for what is in the graph.

    Each half is named on its own, so the default source, a file, is what a half without one keeps.
    """
    arguments = []
    if key.private_key_source != None:
        arguments += ["--private-key-source", key.private_key_source]
    if key.certificate_source != None:
        arguments += ["--certificate-source", key.certificate_source]
    return arguments

def _signing_key_impl(ctx: AnalysisContext) -> list[Provider]:
    # The box is an input of the action, so every change to the box reruns it. `ukify genkey` creates a
    # random pair, and every new pair changes every artifact signed with it. The action therefore writes
    # the pair into a kept directory, whose path depends only on the target. It runs `ukify genkey` only
    # when that directory contains no pair.
    pair = project.kept_dir(ctx.actions, "pair")
    key = pair.project("signing.key")
    certificate = pair.project("signing.crt")
    ctx.actions.run(
        cmd_args(
            box.run(box = ctx.attrs._box[box.Info]),
            "sh",
            "-c",
            """set -eu
key=$1/signing.key
certificate=$1/signing.crt
if [ -s "$key" ] && [ -s "$certificate" ]; then
    exit 0
fi
# An interrupted run can leave only one file of the pair. ukify fails when a file it writes exists.
mkdir -p "$1"
rm -f "$key" "$certificate"
exec ukify genkey --secureboot-certificate-common-name "$2" \
    --secureboot-private-key="$key" --secureboot-certificate="$certificate"
""",
            "sh",  # $0, which only names the shell in its own diagnostics
            pair.as_output(),
            _GENERATED_CN_PREFIX + ctx.label.name,
        ),
        category = "signing_key",
        # The output contains a private key that is not a function of the action's inputs. Through a shared
        # cache, another workspace would download the same key.
        allow_cache_upload = False,
        local_only = True,
        no_outputs_cleanup = True,
    )
    return [
        DefaultInfo(
            sub_targets = {
                "cert": [DefaultInfo(default_output = certificate)],
                "key": [DefaultInfo(default_output = key)],
            }
        ),
        SigningKeyInfo(certificate = certificate, private_key = key),
    ]

generate_signing_key = rule(
    impl = _signing_key_impl,
    attrs = {
        "_box": attrs.exec_dep(providers = [box.Info], default = "tine//distribution:tools.box"),
    },
    doc = """Mint a development signing key pair as a build artifact.

    `ukify genkey` produces the pair once per workspace into buck-out, so nothing secret is committed,
    and anyone who wants one by hand can run `ukify genkey` directly. Rebuilds reuse the pair, so signed
    artifacts stay byte-identical when nothing else changes. After a `buck clean`, the next build generates
    a new pair. The build never uploads the pair to a cache. `:<name>[cert]` and `:<name>[key]` are the
    PEM artifacts.

    The certificate is named `tine.generated.<name>`, to signify that it is not an official
    production key.
    """,
)

def _derived_signing_key_impl(ctx: AnalysisContext) -> list[Provider]:
    common_name = _GENERATED_CN_PREFIX + ctx.label.name
    # x509 limits a common name to 64 characters. Without the check, a long target name fails in the
    # action with a Python traceback.
    if len(common_name) > 64:
        fail(
            "derived_signing_key: the name {!r} is too long, the certificate's common name {!r} must have at most 64 characters".format(
                ctx.label.name, common_name
            )
        )
    key = ctx.actions.declare_output("signing.key")
    certificate = ctx.actions.declare_output("signing.crt")
    ctx.actions.run(
        cmd_args(
            box.run(box = ctx.attrs._box[box.Info], exe = ctx.attrs._derive),
            common_name,
            key.as_output(),
            certificate.as_output(),
        ),
        category = "signing_key",
        # Anyone who knows the name can compute the pair, so a shared cache may hold it.
        allow_cache_upload = True,
    )
    return [
        DefaultInfo(
            sub_targets = {
                "cert": [DefaultInfo(default_output = certificate)],
                "key": [DefaultInfo(default_output = key)],
            }
        ),
        SigningKeyInfo(certificate = certificate, private_key = key),
    ]

derived_signing_key = rule(
    impl = _derived_signing_key_impl,
    attrs = {
        "_box": attrs.exec_dep(providers = [box.Info], default = "tine//distribution:tools.box"),
        "_derive": attrs.exec_dep(default = "tine//image:signing-key"),
    },
    doc = """Derive a development ECDSA P-256 signing key pair from the target name.

    The pair is a function of the name alone, so every build, workspace and project that uses the
    same name gets the same pair. Images from different projects can then trust each other's
    signatures without copying a certificate between them. Anyone who knows the name can compute
    the private key, so never enroll the certificate on real hardware. `:<name>[cert]` and
    `:<name>[key]` are the PEM artifacts.

    UEFI firmware only enrolls certificates with RSA keys, so a P-256 key can't sign for Secure
    Boot. Use `generate_signing_key` for that role. The kernel and systemd accept P-256 for
    dm-verity signatures.

    The pair is derived in the tools box of the default release. The certificate's signature needs
    python-cryptography 45 or newer in that box.

    The certificate is named `tine.generated.<name>`, to signify that it is not an official
    production key.
    """,
)

def _pem_signing_key_impl(ctx: AnalysisContext) -> list[Provider]:
    return [
        DefaultInfo(sub_targets = {"cert": [DefaultInfo(default_output = ctx.attrs.certificate)]}),
        SigningKeyInfo(certificate = ctx.attrs.certificate, private_key = ctx.attrs.private_key),
    ]

pem_signing_key = rule(
    impl = _pem_signing_key_impl,
    attrs = {
        "certificate": attrs.source(doc = "PEM certificate"),
        "private_key": attrs.source(doc = "PEM private key"),
    },
    doc = """Adopt a committed PEM pair as a signing key.

    The material is a stable build input, so the whole signed image graph stays cacheable and every
    build enrols the same certificate. Such a key is public to everyone with repository access: use it
    for test images only, and never enrol it on real hardware. `:<name>[cert]` is the certificate, as
    it is on every other key rule, so an image installing one need not know which rule it came from.
    """,
)

# Local check rather than image.bzl's check_name, which the load cycle puts out of reach.
def _check_label(what: str, value: str) -> str:
    if not regex_match(_LABEL_PATTERN, value):
        fail("pkcs11_signing_key: {} must be non-empty and contain no control character, got {!r}".format(what, value))
    return value

def _percent_encode(value: str) -> str:
    utf8 = bytes(value)
    encoded = []
    for index in range(len(utf8)):
        byte = utf8[index]
        encoded.append(chr(byte) if chr(byte) in _UNRESERVED else "%" + _HEX[byte >> 4] + _HEX[byte & 0xF])
    return "".join(encoded)

def pkcs11_uris(
    token: str,
    object: str | None = None,
    id: str | None = None,
    certificate_object: str | None = None,
) -> (str, str):
    """Return the URI of the private key, without its query, and the URI of the certificate."""
    prefix = "pkcs11:token=" + _percent_encode(_check_label("token", token))
    selector = []
    if id:
        if not regex_match(_ID_PATTERN, id):
            fail("pkcs11_signing_key: id must be hex digits, two per byte, got {!r}".format(id))
        selector.append("id=" + "".join(["%" + id[i : i + 2].upper() for i in range(0, len(id), 2)]))
    if object or not id:
        selector.append("object=" + _percent_encode(_check_label("object", object or token)))
    if certificate_object:
        certificate_selector = ["object=" + _percent_encode(_check_label("certificate_object", certificate_object))]
    else:
        certificate_selector = selector
    return (
        ";".join([prefix] + selector + ["type=private"]),
        ";".join([prefix] + certificate_selector + ["type=cert"]),
    )

def _check_host_path(what: str, path: str) -> str:
    """Reject a host path a bind cannot carry or an action should not depend on."""
    if not path.startswith("/"):
        fail("pkcs11_signing_key: {} must be an absolute host path, got {!r}".format(what, path))
    for char in _PATH_DELIMITERS:
        if char in path:
            fail("pkcs11_signing_key: {} cannot contain {!r}, got {!r}".format(what, char, path))
    if "buck-out" in path.split("/"):
        fail("pkcs11_signing_key: {} must not name a build artifact, got {!r}".format(what, path))
    return path

def pkcs11_signing_key(
    name: str,
    section: str = "signing",
    target_compatible_with: list[str] | Select | None = None,
    **kwargs,
) -> None:
    """Declare a key held by a PKCS#11 token, addressed by one build configuration section.

    `<section>.token` names the token, `<section>.object` and `<section>.id` pick the key out of it, and
    `<section>.pin-file` and `<section>.socket` reach it. `<section>.socket` defaults to the socket of
    p11-kit's user unit. Coordinates are host state, so they come from configuration rather than from the
    graph. One section holds one key: a build signing several roles gives each its own, so a role is
    configured, or left unconfigured, in one place.

    Without a token there is nothing here to sign with, so the key becomes a target no configuration
    can build: `//...` skips it, and only an image that actually reaches for it fails. It never
    stands in a generated key for a token it was not given: an image meant to be signed by a token
    that quietly ships one from buck-out instead is the failure worth being loud about, and which
    key an image signs with is the caller's to name.
    """
    token = read_config(section, "token")
    # p11-kit's user unit p11-kit-server.socket listens on $XDG_RUNTIME_DIR/p11-kit/pkcs11. bin/tine
    # writes XDG_RUNTIME_DIR as tine.runtime-dir, and leaves it out when the variable is unset.
    runtime_dir = read_root_config("tine", "runtime-dir")
    _pkcs11_signing_key(
        name = name,
        id = read_config(section, "id"),
        object = read_config(section, "object"),
        pin_file = read_config(section, "pin-file"),
        section = section,
        socket = read_config(section, "socket") or (runtime_dir + "/p11-kit/pkcs11" if runtime_dir else None),
        token = token,
        # Added to the caller's own constraints rather than replacing them, and a `select()` among
        # them survives the concatenation.
        target_compatible_with = (target_compatible_with or []) + ([] if token else [_UNCONFIGURED]),
        **kwargs,
    )

def _extract_certificate(ctx: AnalysisContext, key: SigningKeyInfo) -> Artifact:
    """Read a key's certificate out of whatever holds it, as a PEM artifact.

    An image installs a certificate as a file, which a key addressed by URI has none of. keyutil
    loads it through the provider the signing tools already reach the key with, so this needs no
    second way to address a token, and writes PEM on stdout, hence the shell wrapper.
    """
    certificate = ctx.actions.declare_output("signing.crt")
    access = merge_signing_access([key])
    ctx.actions.run(
        cmd_args(
            box.run(box = ctx.attrs._box[box.Info], ro_binds = access.ro_binds, setenv = access.setenv),
            "sh",
            "-c",
            """set -eu
exec > "$1"
shift
exec "$@"
""",
            "sh",  # $0, which only names the shell in its own diagnostics
            certificate.as_output(),
            _KEYUTIL,
            "extract-certificate",
            "--certificate",
            key.certificate,
            "--certificate-source",
            key.certificate_source,
        ),
        category = "signing_certificate",
        **external_signing_execution(access),
    )
    return certificate

def _pkcs11_signing_key_impl(ctx: AnalysisContext) -> list[Provider]:
    # Analysis is the first point at which something signing with this key has been found, so a
    # configuration that never filled the coordinates in only becomes an error here.
    missing = [name for name in ("pin_file", "socket", "token") if not getattr(ctx.attrs, name)]
    if missing:
        fail(
            "pkcs11_signing_key: signing with {} requires {}".format(
                ctx.label.raw_target(),
                ", ".join(["{}.{}".format(ctx.attrs.section, name.replace("_", "-")) for name in missing]),
            ),
        )

    # A certificate handed to us replaces the token's, so its label is never looked up or checked.
    certificate_object = None if ctx.attrs.certificate else ctx.attrs.certificate_object
    private_key_uri, certificate_uri = pkcs11_uris(ctx.attrs.token, ctx.attrs.object, ctx.attrs.id, certificate_object)
    pin_file = _check_host_path("pin_file", ctx.attrs.pin_file)
    socket = _check_host_path("socket", ctx.attrs.socket)

    # A bind destination is created as a directory unless the source is a regular file, so a socket
    # can only be exposed by way of the directory holding it.
    host_directory, _, socket_name = socket.rpartition("/")
    if not host_directory or not socket_name:
        fail("pkcs11_signing_key: socket must name a file in a directory below /, got {!r}".format(socket))

    sandbox_socket = _SIGNING_CONFIG_DIR + socket
    sandbox_pin = _SIGNING_CONFIG_DIR + pin_file

    key = SigningKeyInfo(
        # A certificate handed to us is a file, which is a source of its own, so the token holds
        # only the private key and no action has to reach it to publish a certificate.
        certificate = ctx.attrs.certificate or certificate_uri,
        certificate_source = None if ctx.attrs.certificate else "provider:pkcs11",
        # pin-source rather than pin-value: the URI lands in spec files and tool command lines,
        # neither secret. RFC 7512 puts it in the query component, hence the '?'
        private_key = private_key_uri + "?pin-source=file:" + sandbox_pin,
        private_key_source = "provider:pkcs11",
        pin_file = sandbox_pin,
        pin_file_openssl_config = ctx.attrs._pin_file_openssl_config,
        ro_binds = {host_directory: _SIGNING_CONFIG_DIR + host_directory, pin_file: sandbox_pin},
        # pkcs11-provider loads p11-kit's proxy module, and every box configures p11-kit to load its
        # client module, see package/installer.py.
        setenv = {"P11_KIT_SERVER_ADDRESS": "unix:path={}".format(sandbox_socket)},
    )
    return [
        # `[cert]` for the same reason a generated key has one: an image installs a certificate as a
        # file, and a role reads it off the key it was given rather than off how that key is held.
        DefaultInfo(
            sub_targets = {
                "cert": [DefaultInfo(default_output = ctx.attrs.certificate or _extract_certificate(ctx, key))],
            },
        ),
        key,
    ]

_pkcs11_signing_key = rule(
    impl = _pkcs11_signing_key_impl,
    attrs = {
        "certificate": attrs.option(
            attrs.source(),
            default = None,
            doc = "PEM certificate for the key; taken from the token when unset",
        ),
        "certificate_object": attrs.option(
            attrs.string(),
            default = None,
            doc = "the certificate's CKA_LABEL in the token; without it the certificate has the key's label and ID",
        ),
        "id": attrs.option(attrs.string(), default = None, doc = "the key's CKA_ID, as hex"),
        "object": attrs.option(
            attrs.string(),
            default = None,
            doc = "the key's CKA_LABEL; defaults to the token label when id is unset too",
        ),
        "pin_file": attrs.option(
            attrs.string(),
            default = None,
            doc = "host path to a file with the token PIN on its first line",
        ),
        "section": attrs.string(doc = "the build configuration section the coordinates came from"),
        "socket": attrs.option(attrs.string(), default = None, doc = "host path of the p11-kit server socket"),
        "token": attrs.option(attrs.string(), default = None, doc = "the token label"),
        "_box": attrs.exec_dep(providers = [box.Info], default = "tine//distribution:tools.box"),
        "_pin_file_openssl_config": attrs.source(default = "tine//image:pkcs11-openssl.cnf"),
    },
    doc = """Address a key held by a PKCS#11 token reachable over a p11-kit server socket.

    Declared through `pkcs11_signing_key()`, which reads the coordinates a section configures.
    Each is optional so that a key can be declared from configuration that has none of them yet; a
    key something signs with needs all three, and says so naming the options it was short of.

    The certificate is addressed on its own: a committed PEM keeps the material a build input and
    leaves the token holding nothing but the private key, and without one the token is asked for it.
    Nothing checks that such a certificate belongs to the key in the token.
    """,
)
