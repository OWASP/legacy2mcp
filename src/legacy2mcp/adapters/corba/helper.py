"""Private JSON lines protocol. Native ORB imports stay in this interpreter."""

import json
import os
import re
import sys
import tempfile
from pathlib import Path

# -I excludes the working directory and user site. Import only our sibling code.
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from values import call, describe  # noqa: E402


def load_contract(config):
    import omniORB

    # Let both backends see exactly the same preprocessed IDL. Generated
    # stubs provide the wire implementation, the AST preserves names/modes.
    with tempfile.TemporaryDirectory() as work:
        os.environ["CORBA_INTERFACE_ID"] = config["interface_id"]
        os.environ["CORBA_OPERATIONS"] = json.dumps(config["operations"])
        options = ["-p" + str(HERE), "-bcorba_contract", "-C" + work]
        options.extend("-I" + root for root in config["include_dirs"])
        omniORB.importIDL(config["idl_file"], options)
        metadata = Path(work, "contract.json").read_text(encoding="utf-8")
        return json.loads(metadata)


def resolve(orb, config, reference):
    import omniORB

    if config["ior_env"]:
        if not re.fullmatch("IOR:[0-9a-fA-F]+", reference):
            raise ValueError()
        obj = orb.string_to_object(reference)
    else:
        import CosNaming

        service = orb.string_to_object(config["naming_endpoint"])._narrow(CosNaming.NamingContext)
        obj = service.resolve([CosNaming.NameComponent(n, "") for n in config["name_path"]])
    interface = omniORB.objrefMapping[config["interface_id"]]
    target = obj._narrow(interface)
    if target is None:
        raise ValueError()
    return target


def serve(config, protocol):
    from omniORB import CORBA

    reference = os.environ.pop("CORBA_TARGET_IOR", "")
    operations = load_contract(config)
    maximum = config["max_sequence_items"]
    schemas = {}
    for name in config["operations"]:
        op = operations[name]  # a missing operation means the configured interface drifted
        try:
            schemas[name] = describe(op, maximum) if op else None
        except ValueError:
            schemas[name] = None

    orb = CORBA.ORB_init(["corba-helper"], CORBA.ORB_ID)
    try:
        try:
            target = resolve(orb, config, reference)
        except Exception:
            protocol({"error": "resolution"})
            return
        protocol({"result": schemas})
        for line in sys.stdin.buffer:
            request = json.loads(line)
            if request == {"close": True}:
                return
            name = request["operation"]
            if not schemas.get(name):
                protocol({"error": "invalid"})
                continue
            try:
                result = call(target, name, operations[name], request["arguments"], maximum)
                protocol({"result": result})
            except CORBA.UserException:
                protocol({"error": "user"})
            except CORBA.SystemException as exc:
                category = {
                    CORBA.NO_PERMISSION: "denied", CORBA.BAD_PARAM: "invalid",
                    CORBA.COMM_FAILURE: "unavailable", CORBA.TRANSIENT: "unavailable",
                    CORBA.OBJECT_NOT_EXIST: "unavailable", CORBA.TIMEOUT: "timeout",
                }.get(type(exc), "remote")
                protocol({"error": category})
            except (ValueError, TypeError, OverflowError):
                protocol({"error": "invalid"})
            except Exception:
                protocol({"error": "remote"})
    finally:
        orb.shutdown(True)
        orb.destroy()


if __name__ == "__main__":
    # Keep native diagnostics and stub prints off the protocol pipe.
    stream = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)

    def send(reply):
        data = json.dumps(reply, allow_nan=False).encode("ascii")
        if len(data) > 1048576:
            data = b'{"error":"size"}'
        stream.write(data + b"\n")
        stream.flush()

    try:
        serve(json.loads(sys.stdin.buffer.readline()), send)
    except ImportError:
        send({"error": "setup"})
    except Exception:
        send({"error": "contract"})
