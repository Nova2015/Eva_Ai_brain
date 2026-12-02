"""
EVA Automatic CAD Generator
============================
Generates CAD models automatically:
- 2D Drafts (.dxf)
- 3D Models (.step, .stl)
- Assembly drawings
- Technical specs
- Bill of Materials

Supports: ezdxf (DXF), cadquery (STEP/STL), PIL (images)
"""

import os
import json
from pathlib import Path
from datetime import datetime
from typing import Dict, List, Optional, Tuple
import math

import re

CAD_JOBS_DIR = Path(os.getenv("EVA_CAD_JOBS", "/tmp/eva_cad_jobs")).expanduser().resolve()
CAD_JOBS_DIR.mkdir(parents=True, exist_ok=True)


def get_job_directory(job_id: str, create: bool = False) -> Path:
    """Return a validated job directory contained within the configured CAD root."""
    if not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", job_id):
        raise ValueError("Invalid CAD job_id")
    root = CAD_JOBS_DIR.resolve()
    job_dir = (root / job_id).resolve()
    try:
        job_dir.relative_to(root)
    except ValueError:
        raise ValueError("CAD job directory escapes the configured storage root")
    if create:
        job_dir.mkdir(parents=True, exist_ok=True)
        resolved = job_dir.resolve()
        try:
            resolved.relative_to(root)
        except ValueError:
            raise ValueError("CAD job directory escapes the configured storage root")
        job_dir = resolved
    return job_dir

# ── 2D Drafting with ezdxf ────────────────────────────────────────────────────

def generate_2d_draft(
    title: str,
    dimensions: Dict,
    parts: List[Dict],
    scale: float = 1.0,
    output_path: Optional[str] = None
) -> str:
    """
    Generate 2D technical draft (.dxf)

    dimensions: {width, height, depth, material}
    parts: [{name, x, y, width, height, type}]
    """
    try:
        import ezdxf
    except ImportError:
        raise RuntimeError("Install ezdxf: pip install ezdxf")

    # Create DXF document
    doc = ezdxf.new()
    msp = doc.modelspace()

    # Title block
    msp.add_text(title, dxfattribs={'height': 20, 'color': 1})
    msp.add_text(f"Scale: 1:{int(scale)}", dxfattribs={'height': 10, 'color': 7}).set_pos((0, -30))
    msp.add_text(f"Created: {datetime.now().strftime('%Y-%m-%d')}", dxfattribs={'height': 8, 'color': 7}).set_pos((0, -50))

    # Main outline
    width = dimensions.get('width', 100)
    height = dimensions.get('height', 100)

    outline = msp.add_lwpolyline([(0, 0), (width, 0), (width, height), (0, height)], dxfattribs={'color': 1})
    outline.close(True)

    # Add parts
    color_map = {'hole': 3, 'feature': 2, 'edge': 1, 'annotation': 7}

    for part in parts:
        x = part.get('x', 0)
        y = part.get('y', 0)
        w = part.get('width', 10)
        h = part.get('height', 10)
        ptype = part.get('type', 'feature')
        name = part.get('name', 'Part')

        # Draw part rectangle
        color = color_map.get(ptype, 1)
        rect = msp.add_lwpolyline(
            [(x, y), (x+w, y), (x+w, y+h), (x, y+h)],
            dxfattribs={'color': color, 'linetype': 'CONTINUOUS'}
        )
        rect.close(True)

        # Add label
        msp.add_text(name, dxfattribs={'height': 5, 'color': color}).set_pos((x, y-10))

        # Add dimensions
        if ptype != 'annotation':
            msp.add_dimension_linear(
                base=(x, y),
                p1=(x+w, y),
                dim_type='Horizontal',
                dxfattribs={'color': 4}
            )

    # Add border
    border_margin = 20
    msp.add_lwpolyline(
        [(-border_margin, -border_margin),
         (width+border_margin, -border_margin),
         (width+border_margin, height+border_margin),
         (-border_margin, height+border_margin)],
        dxfattribs={'color': 7, 'linetype': 'DASHED'}
    ).close(True)

    # Save
    if not output_path:
        output_path = f"/tmp/draft_{datetime.now().strftime('%Y%m%d_%H%M%S')}.dxf"

    doc.saveas(output_path)
    return output_path


# ── 3D Modeling with CadQuery ──────────────────────────────────────────────────

def generate_3d_model(
    name: str,
    shape: str,
    dimensions: Dict,
    output_format: str = 'step',
    output_path: Optional[str] = None
) -> str:
    """
    Generate 3D CAD model (.step or .stl)

    shape: 'box', 'cylinder', 'cone', 'sphere', 'bracket'
    dimensions: {width, height, depth, radius, hole_diameter}
    """
    try:
        import cadquery as cq
    except ImportError:
        raise RuntimeError("Install cadquery: pip install cadquery")

    w = dimensions.get('width', 100)
    h = dimensions.get('height', 100)
    d = dimensions.get('depth', 50)
    r = dimensions.get('radius', 10)
    hole_d = dimensions.get('hole_diameter', 5)

    # Create base shape
    if shape == 'box':
        result = cq.Workplane("XY").box(w, h, d)

    elif shape == 'cylinder':
        result = cq.Workplane("XY").cylinder(h, r)

    elif shape == 'cone':
        result = cq.Workplane("XY").cone(d, r1=r, r2=r/2)

    elif shape == 'sphere':
        result = cq.Workplane("XY").sphere(r)

    elif shape == 'bracket':
        # L-shaped bracket
        result = (cq.Workplane("XY")
                  .box(w, h/3, d)
                  .faces(">Z")
                  .workplane()
                  .pushPoints([(w/3, 0), (-w/3, 0)])
                  .hole(hole_d))

        result = (result
                  .faces("<Y")
                  .workplane()
                  .box(w, h/3, d))

    else:
        # Default: box
        result = cq.Workplane("XY").box(w, h, d)

    # Add holes if specified
    if 'holes' in dimensions:
        for hole in dimensions['holes']:
            x, y = hole.get('x', 0), hole.get('y', 0)
            hole_r = hole.get('radius', hole_d/2)
            result = (result
                      .faces(">Z")
                      .workplane()
                      .pushPoints([(x, y)])
                      .hole(hole_r*2))

    # Add fillets/rounds
    if dimensions.get('fillet_radius'):
        result = result.edges("|Z").fillet(dimensions['fillet_radius'])

    # Save
    if not output_path:
        ext = 'step' if output_format == 'step' else 'stl'
        output_path = f"/tmp/model_{name}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.{ext}"

    if output_format == 'step':
        result.val().exportStep(output_path)
    elif output_format == 'stl':
        result.val().exportStl(output_path)

    return output_path


# ── Assembly Drawing Generation ────────────────────────────────────────────────

def generate_assembly_drawing(
    assembly_name: str,
    components: List[Dict],
    assembly_type: str = 'exploded',
    output_path: Optional[str] = None
) -> Dict:
    """
    Generate assembly drawing with BOM and explosion view

    components: [{name, qty, part_number, material, weight}]
    assembly_type: 'exploded', 'assembled', 'iso'
    """
    try:
        import ezdxf
    except ImportError:
        raise RuntimeError("Install ezdxf: pip install ezdxf")

    doc = ezdxf.new()
    msp = doc.modelspace()

    # Title
    msp.add_text(f"Assembly: {assembly_name}", dxfattribs={'height': 30, 'color': 1})
    msp.add_text(f"View: {assembly_type.upper()}", dxfattribs={'height': 15, 'color': 2}).set_pos((0, -40))

    # Component list with callouts
    y_offset = -80
    for i, comp in enumerate(components, 1):
        # Callout number
        callout_y = y_offset - (i * 30)

        # Circle with number
        msp.add_circle(
            center=(20, callout_y),
            radius=8,
            dxfattribs={'color': 3}
        )
        msp.add_text(str(i), dxfattribs={'height': 12, 'color': 3}).set_pos((16, callout_y-4))

        # Component text
        text = (f"{i}. {comp.get('name', 'Part')} "
                f"(Qty: {comp.get('qty', 1)}) "
                f"PN: {comp.get('part_number', 'TBD')}")
        msp.add_text(text, dxfattribs={'height': 10, 'color': 1}).set_pos((40, callout_y))

        # Material & weight
        mat_text = f"Material: {comp.get('material', 'Steel')} | Weight: {comp.get('weight', 'N/A')}"
        msp.add_text(mat_text, dxfattribs={'height': 8, 'color': 7}).set_pos((40, callout_y-12))

    # Save drawing
    if not output_path:
        output_path = f"/tmp/assembly_{assembly_name}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.dxf"

    doc.saveas(output_path)

    # Generate BOM (Bill of Materials)
    bom = generate_bom(components)
    bom_path = output_path.replace('.dxf', '_BOM.json')

    with open(bom_path, 'w') as f:
        json.dump(bom, f, indent=2)

    return {
        'assembly_drawing': output_path,
        'bill_of_materials': bom_path,
        'bom_data': bom,
    }


def generate_bom(components: List[Dict]) -> Dict:
    """Generate Bill of Materials with totals"""
    bom = {
        'date': datetime.now().isoformat(),
        'items': [],
        'summary': {
            'total_parts': 0,
            'total_assemblies': 0,
            'total_weight': 0,
        }
    }

    total_parts = 0
    total_weight = 0

    for i, comp in enumerate(components, 1):
        qty = comp.get('qty', 1)
        weight = float(comp.get('weight', 0)) if comp.get('weight') else 0

        item = {
            'item_number': i,
            'part_name': comp.get('name', 'Unknown'),
            'part_number': comp.get('part_number', f'P{i:04d}'),
            'quantity': qty,
            'material': comp.get('material', 'Steel'),
            'weight_per_unit': weight,
            'total_weight': weight * qty,
            'supplier': comp.get('supplier', 'TBD'),
            'notes': comp.get('notes', ''),
        }

        bom['items'].append(item)
        total_parts += qty
        total_weight += weight * qty

    bom['summary'] = {
        'total_parts': total_parts,
        'total_items': len(components),
        'total_weight': round(total_weight, 2),
        'unit': 'kg',
    }

    return bom


# ── Technical Drawing Generation ──────────────────────────────────────────────

def generate_technical_specs(
    project_name: str,
    specifications: Dict,
    tolerances: Dict,
    materials: List[str],
    output_path: Optional[str] = None
) -> str:
    """Generate technical specification document"""
    try:
        import ezdxf
    except ImportError:
        raise RuntimeError("Install ezdxf: pip install ezdxf")

    doc = ezdxf.new()
    msp = doc.modelspace()

    y = 0

    # Header
    msp.add_text(f"TECHNICAL SPECIFICATION", dxfattribs={'height': 25, 'color': 1})
    msp.add_text(f"Project: {project_name}", dxfattribs={'height': 15, 'color': 2}).set_pos((0, y-30))

    y = -60

    # Dimensions & Tolerances
    msp.add_text("DIMENSIONS & TOLERANCES", dxfattribs={'height': 12, 'color': 3}).set_pos((0, y))
    y -= 20

    for param, value in specifications.items():
        text = f"  {param}: {value}"
        msp.add_text(text, dxfattribs={'height': 10, 'color': 1}).set_pos((0, y))
        y -= 15

    y -= 10

    # Tolerance Info
    msp.add_text("TOLERANCE CLASS", dxfattribs={'height': 12, 'color': 3}).set_pos((0, y))
    y -= 20

    for param, tol in tolerances.items():
        text = f"  {param}: ±{tol}"
        msp.add_text(text, dxfattribs={'height': 10, 'color': 1}).set_pos((0, y))
        y -= 15

    y -= 10

    # Materials
    msp.add_text("MATERIALS", dxfattribs={'height': 12, 'color': 3}).set_pos((0, y))
    y -= 20

    for i, material in enumerate(materials, 1):
        text = f"  {i}. {material}"
        msp.add_text(text, dxfattribs={'height': 10, 'color': 1}).set_pos((0, y))
        y -= 15

    # Footer
    msp.add_text(f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                 dxfattribs={'height': 8, 'color': 7}).set_pos((0, y-30))

    if not output_path:
        output_path = f"/tmp/specs_{project_name}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.dxf"

    doc.saveas(output_path)
    return output_path


# ── Smart CAD Generation from Description ──────────────────────────────────────

def generate_from_description(description: str, job_id: str) -> Dict:
    """
    Parse job description with LLM and auto-generate CAD files

    Input: "Create a 100mm x 50mm x 25mm aluminum bracket with 4 holes"
    Output: {
        'draft_2d': 'model.dxf',
        '3d_model': 'model.step',
        'assembly': 'assembly.dxf',
        'bom': 'bom.json',
        'specs': 'specs.dxf'
    }
    """
    try:
        from groq import Groq
    except ImportError:
        raise RuntimeError("Install groq: pip install groq")

    api_key = os.getenv("GROQ_API_KEY")
    if not api_key:
        raise RuntimeError("GROQ_API_KEY not set")

    client = Groq(api_key=api_key)

    # Parse description with LLM
    parse_prompt = f"""Analyze this CAD job description and extract parameters as JSON only (no markdown):

Description: {description}

Return ONLY valid JSON with this structure (no preamble):
{{
  "project_name": "Name",
  "shape": "box|cylinder|cone|sphere|bracket",
  "dimensions": {{"width": 100, "height": 50, "depth": 25, "hole_diameter": 5}},
  "material": "Aluminum",
  "tolerances": {{"general": 0.1, "holes": 0.05}},
  "holes": [{{"x": 10, "y": 10, "radius": 2.5}}],
  "assembly_parts": [{{"name": "Base Plate", "qty": 1, "material": "Aluminum", "weight": 0.5}}]
}}"""

    resp = client.chat.completions.create(
        model="qwen-2.5-coder-32b",
        messages=[{"role": "user", "content": parse_prompt}],
        temperature=0.3,
    )

    params = json.loads(resp.choices[0].message.content.strip())

    # Generate CAD files
    output_dir = get_job_directory(job_id, create=True)

    # 2D Draft
    draft_path = generate_2d_draft(
        title=params.get('project_name', 'Draft'),
        dimensions=params.get('dimensions', {}),
        parts=params.get('holes', []),
        output_path=str(output_dir / "draft.dxf")
    )

    # 3D Model
    model_path = generate_3d_model(
        name=params.get('project_name', 'model'),
        shape=params.get('shape', 'box'),
        dimensions=params.get('dimensions', {}),
        output_path=str(output_dir / "model.step")
    )

    # Assembly (if multiple parts)
    assembly_parts = params.get('assembly_parts', [])
    if len(assembly_parts) > 1:
        asm_result = generate_assembly_drawing(
            assembly_name=params.get('project_name', 'Assembly'),
            components=assembly_parts,
            output_path=str(output_dir / "assembly.dxf")
        )
        assembly_path = asm_result['assembly_drawing']
        bom_path = asm_result['bill_of_materials']
    else:
        assembly_path = None
        bom_path = None

    # Technical Specs
    specs_path = generate_technical_specs(
        project_name=params.get('project_name', 'Project'),
        specifications=params.get('dimensions', {}),
        tolerances=params.get('tolerances', {'general': 0.1}),
        materials=[params.get('material', 'Steel')],
        output_path=str(output_dir / "specifications.dxf")
    )

    return {
        'job_id': job_id,
        'project_name': params.get('project_name'),
        'files': {
            '2d_draft': draft_path,
            '3d_model': model_path,
            'assembly': assembly_path,
            'bom': bom_path,
            'specifications': specs_path,
        },
        'parameters': params,
    }


# ── Utility Functions ──────────────────────────────────────────────────────────

def get_file_size(filepath: str) -> str:
    """Get human-readable file size"""
    size = Path(filepath).stat().st_size
    for unit in ['B', 'KB', 'MB', 'GB']:
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def list_generated_files(job_id: str) -> List[Dict]:
    """List all CAD files generated for a job"""
    job_dir = get_job_directory(job_id)

    if not job_dir.exists() or not job_dir.is_dir():
        return []

    files = []
    for f in job_dir.iterdir():
        if f.is_file() and not f.is_symlink():
            try:
                f.resolve().relative_to(job_dir.resolve())
            except ValueError:
                continue
            files.append({
                'filename': f.name,
                'type': f.suffix[1:].upper(),
                'size': get_file_size(str(f)),
                'created': datetime.fromtimestamp(f.stat().st_ctime).isoformat(),
                'path': str(f),
            })

    return sorted(files, key=lambda x: x['created'], reverse=True)
