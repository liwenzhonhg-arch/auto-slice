"""Check python-multipart APIs and FastAPI upload route registration."""
import argparse
import importlib
import sys


def multipart_module():
    errors = []
    for name in ("python_multipart", "multipart"):
        try:
            module = importlib.import_module(name)
            parser = importlib.import_module(name + ".multipart")
            if not getattr(module, "__version__", None) or not callable(getattr(parser, "parse_options_header", None)):
                raise ImportError("missing python-multipart APIs")
            if not callable(getattr(parser, "MultipartParser", None)):
                raise ImportError("missing MultipartParser")
            return name
        except (ImportError, AttributeError) as exc:
            errors.append(str(exc))
    raise RuntimeError("python-multipart unavailable or incorrect: " + "; ".join(errors))


def ensure_multipart_compat():
    """Expose verified python-multipart under the names older FastAPI versions import."""
    name = multipart_module()
    if name == "python_multipart":
        for suffix in ("", ".multipart", ".exceptions"):
            module = importlib.import_module("python_multipart" + suffix)
            sys.modules["multipart" + suffix] = module
    return name


def upload_route():
    ensure_multipart_compat()
    from fastapi import FastAPI, File, UploadFile

    app = FastAPI()

    async def upload(file: UploadFile = File(...)):
        return {"filename": file.filename}

    app.add_api_route("/upload", upload, methods=["POST"])
    return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--module-only", action="store_true")
    args = parser.parse_args()
    try:
        print(multipart_module() if args.module_only else upload_route())
    except (ImportError, RuntimeError) as exc:
        parser.exit(1, str(exc) + "\n")
