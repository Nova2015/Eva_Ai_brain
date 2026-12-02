"""
EVA CAD + Email Automation Routes v2
====================================
With automatic CAD model generation (drafting, assembly, 3D)

Workflow:
1. Analyze job → extract CAD parameters
2. Auto-generate → 2D draft, 3D model, assembly, BOM, specs
3. Review generated files
4. Assign & deliver
5. Send to client
"""

import os
import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional, List, Dict, Any

from fastapi import APIRouter, HTTPException, BackgroundTasks, Depends
from pydantic import BaseModel

from training_jobs import require_train_admin

from cad_generator import (
    generate_from_description,
    list_generated_files,
    generate_2d_draft,
    generate_3d_model,
    generate_assembly_drawing,
    generate_technical_specs,
    get_job_directory,
)

router = APIRouter(dependencies=[Depends(require_train_admin)])

def _safe_job_directory(job_id: str, create: bool = False) -> Path:
    try:
        return get_job_directory(job_id, create=create)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


def _safe_job_file(job_id: str, filename: str) -> Path:
    job_dir = _safe_job_directory(job_id)
    if (
        not isinstance(filename, str)
        or not filename
        or filename in {".", ".."}
        or Path(filename).name != filename
        or "/" in filename
        or "\\" in filename
        or "\x00" in filename
    ):
        raise HTTPException(status_code=400, detail="Invalid filename")
    filepath = (job_dir / filename).resolve()
    try:
        filepath.relative_to(job_dir.resolve())
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid filename")
    return filepath

# ── Data Models ───────────────────────────────────────────────────────────────

class AutoGenerateRequest(BaseModel):
    """Request to auto-generate CAD from description"""
    job_id: str
    description: str
    project_name: str = "CAD Project"

class ManualCADRequest(BaseModel):
    """Manual CAD generation with explicit parameters"""
    job_id: str
    project_name: str
    shape: str = "box"  # box, cylinder, cone, sphere, bracket
    dimensions: Dict[str, float]
    material: str = "Steel"
    generate_2d: bool = True
    generate_3d: bool = True
    generate_assembly: bool = False

class ComponentItem(BaseModel):
    """Component for assembly BOM"""
    name: str
    qty: int = 1
    part_number: str = ""
    material: str = "Steel"
    weight: float = 0
    supplier: str = ""
    notes: str = ""

class GeneratedFilesRequest(BaseModel):
    """Request to list/retrieve generated files"""
    job_id: str

# ── Endpoints ─────────────────────────────────────────────────────────────────

@router.post("/generate-auto")
async def auto_generate_cad(req: AutoGenerateRequest, background_tasks: BackgroundTasks):
    """
    AUTO-GENERATE CAD:
    Parse description with LLM → Create 2D draft → 3D model → Assembly → BOM

    Input: "Create 100mm x 50mm aluminum bracket with 4 holes"
    Output: draft.dxf, model.step, assembly.dxf, bom.json, specs.dxf
    """
    try:
        _safe_job_directory(req.job_id, create=True)
        # Queue in background to avoid timeout
        background_tasks.add_task(
            _generate_cad_background,
            job_id=req.job_id,
            description=req.description,
            project_name=req.project_name
        )

        return {
            "ok": True,
            "job_id": req.job_id,
            "status": "generating",
            "message": "CAD generation started. Files will be ready shortly.",
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/generate-manual")
async def manual_generate_cad(req: ManualCADRequest):
    """
    MANUAL CAD GENERATION:
    Specify exact parameters → Generate CAD files
    """
    job_dir = _safe_job_directory(req.job_id, create=True)
    job_dir.mkdir(parents=True, exist_ok=True)

    generated_files = {}

    try:
        # 2D Draft
        if req.generate_2d:
            draft_path = generate_2d_draft(
                title=req.project_name,
                dimensions=req.dimensions,
                parts=[],
                output_path=str(job_dir / "draft_manual.dxf")
            )
            generated_files['draft_2d'] = draft_path

        # 3D Model
        if req.generate_3d:
            model_path = generate_3d_model(
                name=req.project_name,
                shape=req.shape,
                dimensions=req.dimensions,
                output_path=str(job_dir / "model_manual.step")
            )
            generated_files['model_3d'] = model_path

            # Also generate STL for 3D printing
            stl_path = generate_3d_model(
                name=req.project_name,
                shape=req.shape,
                dimensions=req.dimensions,
                output_format='stl',
                output_path=str(job_dir / "model_3dprint.stl")
            )
            generated_files['model_3dprint'] = stl_path

        # Save parameters
        params_file = job_dir / "parameters.json"
        params_file.write_text(json.dumps({
            "project_name": req.project_name,
            "shape": req.shape,
            "dimensions": req.dimensions,
            "material": req.material,
            "generated_at": datetime.now().isoformat(),
        }, indent=2))

        # Save job metadata
        job_meta = job_dir / "metadata.json"
        job_meta.write_text(json.dumps({
            "job_id": req.job_id,
            "project_name": req.project_name,
            "type": "manual_cad",
            "status": "generated",
            "files": generated_files,
            "created_at": datetime.now().isoformat(),
        }, indent=2))

        return {
            "ok": True,
            "job_id": req.job_id,
            "project_name": req.project_name,
            "generated_files": generated_files,
            "files_list": list_generated_files(req.job_id),
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/generate-assembly")
async def generate_assembly(job_id: str, assembly_name: str, components: List[ComponentItem]):
    """
    GENERATE ASSEMBLY DRAWING + BOM

    Creates assembly view with component callouts and Bill of Materials
    """
    job_dir = _safe_job_directory(job_id, create=True)
    job_dir.mkdir(parents=True, exist_ok=True)

    try:
        # Convert Pydantic models to dicts
        comp_dicts = [c.dict() for c in components]

        # Generate assembly
        asm_result = generate_assembly_drawing(
            assembly_name=assembly_name,
            components=comp_dicts,
            assembly_type='exploded',
            output_path=str(job_dir / "assembly_generated.dxf")
        )

        return {
            "ok": True,
            "job_id": job_id,
            "assembly_drawing": asm_result['assembly_drawing'],
            "bill_of_materials": asm_result['bill_of_materials'],
            "bom_data": asm_result['bom_data'],
            "files_list": list_generated_files(job_id),
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/generate-specs")
async def generate_specs(
    job_id: str,
    project_name: str,
    specifications: Dict[str, str],
    tolerances: Dict[str, float],
    materials: List[str]
):
    """
    GENERATE TECHNICAL SPECIFICATIONS

    Creates DXF with all dimensional specs, tolerances, materials
    """
    job_dir = _safe_job_directory(job_id, create=True)
    job_dir.mkdir(parents=True, exist_ok=True)

    try:
        specs_path = generate_technical_specs(
            project_name=project_name,
            specifications=specifications,
            tolerances=tolerances,
            materials=materials,
            output_path=str(job_dir / "specifications_generated.dxf")
        )

        return {
            "ok": True,
            "job_id": job_id,
            "specs_file": specs_path,
            "project_name": project_name,
            "files_list": list_generated_files(job_id),
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/files/{job_id}")
async def get_generated_files(job_id: str):
    """Get all CAD files generated for a job"""
    try:
        _safe_job_directory(job_id)
        files = list_generated_files(job_id)

        if not files:
            raise HTTPException(status_code=404, detail="No files found for this job")

        # Group by file type
        grouped = {
            'drafts_2d': [f for f in files if f['type'] in ['DXF', 'PDF']],
            'models_3d': [f for f in files if f['type'] in ['STEP', 'STL', 'IGES']],
            'documents': [f for f in files if f['type'] in ['JSON', 'TXT']],
        }

        return {
            "ok": True,
            "job_id": job_id,
            "total_files": len(files),
            "files": files,
            "grouped": grouped,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/download/{job_id}/{filename}")
async def download_file(job_id: str, filename: str):
    """Download generated CAD file"""
    filepath = _safe_job_file(job_id, filename)

    if not filepath.is_file():
        raise HTTPException(status_code=404, detail="File not found")

    from fastapi.responses import FileResponse
    return FileResponse(
        path=filepath,
        media_type='application/octet-stream',
        filename=filename
    )


@router.post("/preview/{job_id}/{filename}")
async def preview_cad_file(job_id: str, filename: str):
    """Get file info and preview metadata"""
    filepath = _safe_job_file(job_id, filename)

    if not filepath.is_file():
        raise HTTPException(status_code=404, detail="File not found")

    return {
        "ok": True,
        "filename": filename,
        "path": str(filepath),
        "size": filepath.stat().st_size,
        "type": filepath.suffix[1:].upper(),
        "created": datetime.fromtimestamp(filepath.stat().st_ctime).isoformat(),
        "info": f"CAD file ({filepath.suffix}) ready for download",
    }


@router.post("/batch-generate")
async def batch_generate(
    job_id: str,
    descriptions: List[str],
    background_tasks: BackgroundTasks
):
    """
    BATCH GENERATE multiple CAD models from descriptions

    Useful for multi-part assemblies
    """
    try:
        if len(job_id) > 110:
            raise HTTPException(status_code=400, detail="job_id is too long for batch generation")
        job_dir = _safe_job_directory(job_id, create=True)
        job_dir.mkdir(parents=True, exist_ok=True)

        batch_id = str(uuid.uuid4())[:8]

        for i, desc in enumerate(descriptions, 1):
            background_tasks.add_task(
                _generate_cad_background,
                job_id=f"{job_id}_part_{i}",
                description=desc,
                project_name=f"Part {i}"
            )

        return {
            "ok": True,
            "batch_id": batch_id,
            "job_id": job_id,
            "parts": len(descriptions),
            "status": "generating",
            "message": f"Generating {len(descriptions)} CAD files...",
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── Background Tasks ───────────────────────────────────────────────────────────

def _generate_cad_background(job_id: str, description: str, project_name: str):
    """Background task: Auto-generate CAD files"""
    try:
        result = generate_from_description(description, job_id)

        # Save result metadata
        result_file = _safe_job_directory(job_id, create=True) / "generation_result.json"
        result_file.write_text(json.dumps(result, indent=2, default=str))

        print(f"✅ CAD generation complete for {job_id}")
    except Exception as e:
        print(f"❌ CAD generation failed for {job_id}: {e}")

        # Save error
        error_file = _safe_job_directory(job_id, create=True) / "generation_error.json"
        error_file.write_text(json.dumps({
            "error": str(e),
            "timestamp": datetime.now().isoformat(),
        }, indent=2))


# ── Helper: Check Generation Status ────────────────────────────────────────────

@router.get("/status/{job_id}")
async def check_generation_status(job_id: str):
    """Check CAD generation status"""
    job_dir = _safe_job_directory(job_id)

    if not job_dir.exists():
        return {
            "ok": True,
            "job_id": job_id,
            "status": "not_found",
            "message": "Job not yet created",
        }

    # Check for result
    result_file = _safe_job_file(job_id, "generation_result.json")
    error_file = _safe_job_file(job_id, "generation_error.json")

    if result_file.exists():
        result = json.loads(result_file.read_text())
        return {
            "ok": True,
            "job_id": job_id,
            "status": "completed",
            "result": result,
            "files": list_generated_files(job_id),
        }
    elif error_file.exists():
        error = json.loads(error_file.read_text())
        return {
            "ok": False,
            "job_id": job_id,
            "status": "failed",
            "error": error['error'],
        }
    else:
        return {
            "ok": True,
            "job_id": job_id,
            "status": "generating",
            "message": "Still generating CAD files...",
        }
