from pathlib import Path
from math import isclose

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from calibration import (
    add_calibration_point,
    calculate_calibration,
    clear_calibration_data,
    delete_calibration_point,
    estimate_concentration,
    load_calibration_data,
)
from image_analysis import analyze_delta_e


# ============================================================
# PATHS / CONFIG
# ============================================================

BASE_DIR = Path(__file__).resolve().parent

# Render runs on Linux, so folder names are case-sensitive.
# Support both lowercase/uppercase and both common project layouts:
#
# Fresen/
# ├── Backend/
# │   └── main.py
# └── frontend/   (recommended)
#
# or Backend/frontend/
_FRONTEND_CANDIDATES = [
    BASE_DIR.parent / "frontend",
    BASE_DIR.parent / "Frontend",
    BASE_DIR / "frontend",
    BASE_DIR / "Frontend",
]

FRONTEND_DIR = next(
    (path for path in _FRONTEND_CANDIDATES if path.is_dir()),
    None,
)

if FRONTEND_DIR is None:
    checked = "\n".join(f"- {path}" for path in _FRONTEND_CANDIDATES)
    raise RuntimeError(
        "Không tìm thấy thư mục frontend. Render đã kiểm tra các đường dẫn:\n"
        f"{checked}\n"
        "Hãy bảo đảm GitHub có folder frontend (hoặc Frontend) chứa index.html, app.js và style.css."
    )

MAX_UPLOAD_BYTES = 15 * 1024 * 1024
SAFE_N_THRESHOLD_MG_PER_100G = 30.0


# ============================================================
# FASTAPI APP
# ============================================================

app = FastAPI(
    title="Fresen API",
    version="1.2.0",
    description="pH-sensitive food-film colour analysis API",
)

# Same-origin serving is used in the supplied project. CORS is kept permissive
# during school-project development so a separate local frontend can still call it.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ============================================================
# REQUEST MODELS / HELPERS
# ============================================================

class CalibrationPointIn(BaseModel):
    n: float = Field(ge=0)
    delta_e: float = Field(ge=0)


def api_error(exc: Exception, status_code: int = 400) -> HTTPException:
    return HTTPException(status_code=status_code, detail=str(exc))


async def read_image(upload: UploadFile) -> bytes:
    if upload.content_type and not upload.content_type.startswith("image/"):
        raise HTTPException(status_code=415, detail="File tải lên phải là hình ảnh.")

    content = await upload.read()
    if not content:
        raise HTTPException(status_code=400, detail="File hình ảnh rỗng.")
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Mỗi ảnh phải nhỏ hơn 15 MB.")
    return content


# ============================================================
# HEALTH
# ============================================================

@app.get("/api/health")
def health():
    return {
        "ok": True,
        "name": "Fresen API",
        "frontend_dir": str(FRONTEND_DIR),
    }


# ============================================================
# CALIBRATION API
# ============================================================

@app.get("/api/calibration")
def get_calibration():
    try:
        return {
            "points": load_calibration_data(),
            "model": calculate_calibration(),
        }
    except Exception as exc:
        raise api_error(exc)


@app.post("/api/calibration")
def create_calibration_point(point: CalibrationPointIn):
    try:
        points = add_calibration_point(point.n, point.delta_e)
        return {"points": points, "model": calculate_calibration()}
    except Exception as exc:
        raise api_error(exc)


@app.delete("/api/calibration/{index}")
def remove_calibration_point(index: int):
    try:
        points = delete_calibration_point(index)
        return {"points": points, "model": calculate_calibration()}
    except IndexError as exc:
        raise api_error(exc, 404)
    except Exception as exc:
        raise api_error(exc)


@app.delete("/api/calibration")
def remove_all_calibration_points():
    clear_calibration_data()
    return {"points": [], "model": None}


# ============================================================
# IMAGE ANALYSIS API
# ============================================================

@app.post("/api/analyze")
async def analyze(
    reference: UploadFile = File(...),
    sample: UploadFile = File(...),
    reference_x: float = Form(...),
    reference_y: float = Form(...),
    sample_x: float = Form(...),
    sample_y: float = Form(...),
    radius_ratio: float = Form(0.015),
):
    try:
        reference_bytes = await read_image(reference)
        sample_bytes = await read_image(sample)

        result = analyze_delta_e(
            reference_bytes,
            sample_bytes,
            reference_x,
            reference_y,
            sample_x,
            sample_y,
            radius_ratio,
        )

        model = calculate_calibration()
        estimate = estimate_concentration(result["deltaE"]) if model else None

        freshness = None
        if estimate is not None:
            estimated_n = float(estimate["value"])
            raw_n = float(estimate["raw_value"])
            threshold = SAFE_N_THRESHOLD_MG_PER_100G
            # Suppress floating-point noise exactly at the decision boundary.
            if isclose(estimated_n, threshold, rel_tol=0.0, abs_tol=1e-9):
                estimated_n = threshold
                estimate["value"] = threshold
            # Do not treat a negative inverse-regression result as fresh.
            within_range = bool(estimate["within_calibration_range"] and raw_n >= 0)
            estimate["within_calibration_range"] = within_range
            is_spoiled = estimated_n > threshold if raw_n >= 0 else None

            # A threshold-relative index, NOT a biological spoilage percentage.
            threshold_percent = 100.0 * estimated_n / threshold if raw_n >= 0 else None
            excess_percent = max(0.0, threshold_percent - 100.0) if threshold_percent is not None else None
            if raw_n < 0:
                message = "Mô hình cho N âm trước khi giới hạn về 0. Không thể đánh giá mẫu đáng tin cậy."
                status = "undetermined"
            elif is_spoiled:
                message = "N ước tính vượt ngưỡng đánh giá của dự án. Không nên sử dụng mẫu."
                status = "spoiled"
            else:
                message = "N ước tính không vượt ngưỡng đánh giá của dự án. Không xác nhận an toàn thực phẩm."
                status = "usable"
            if not within_range:
                message += " Kết quả nằm ngoài phạm vi đường chuẩn; cần kiểm tra lại bằng phương pháp thực nghiệm."

            freshness = {
                "threshold": threshold,
                "unit": "mg/100g",
                "is_spoiled": is_spoiled,
                "status": status,
                "message": message,
                "threshold_percent": threshold_percent,
                "excess_percent": excess_percent,
                "index_kind": "N_relative_to_threshold",
                "within_calibration_range": within_range,
            }

        return {
            **result,
            "estimated_n": estimate,
            "calibration": model,
            "freshness": freshness,
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise api_error(exc)


# ============================================================
# FRONTEND
# ============================================================

@app.get("/")
def frontend_home():
    return FileResponse(FRONTEND_DIR / "index.html")


app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")
