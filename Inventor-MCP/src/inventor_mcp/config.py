"""Configuration, verified Inventor 2025 COM constants, and local installation probing."""

from __future__ import annotations

import glob
import os
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from enum import IntEnum
from pathlib import Path
from typing import Any, Literal

try:
    import winreg
except ImportError:  # pragma: no cover - non-Windows fallback
    winreg = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Verified Autodesk Inventor 2025 COM & Registry Constants
# ---------------------------------------------------------------------------

INVENTOR_PROGID = "Inventor.Application"
APPRENTICE_PROGID = "Inventor.ApprenticeServer"
INVENTOR_CLSID = "{B6B5DC40-96E3-11d2-B774-0060B0F159EF}"
APPRENTICE_CLSID = "{C343ED84-A129-11d3-B799-0060B0F159EF}"

INVENTOR_REGISTRY_KEY = r"SOFTWARE\Autodesk\Inventor\RegistryVersion29.0"
INVENTOR_FILE_PREFS_SUBKEY = r"SOFTWARE\Autodesk\Inventor\RegistryVersion29.0\System\Preferences\File"
INVENTOR_CURRENT_VERSION_KEY = r"SOFTWARE\Autodesk\Inventor\Current Version"

DEFAULT_INVENTOR_BIN_DIR = Path(r"C:\Program Files\Autodesk\Inventor 2025\Bin")
DEFAULT_TEMPLATES_ROOT = Path(r"C:\Users\Public\Documents\Autodesk\Inventor 2025\Templates")
DEFAULT_DESIGN_DATA_ROOT = Path(r"C:\Users\Public\Documents\Autodesk\Inventor 2025\Design Data")
DEFAULT_CATALOG_ROOT = Path(r"C:\Users\Public\Documents\Autodesk\Inventor 2025\Catalog")

# iLogic AddIn GUID (verified from Addins\autodesk.ilogic.inventor.addin)
ILOGIC_ADDIN_GUID = "{3BDD8D79-2179-4B11-8A5A-257B1C0263AC}"

# Sheet Metal Part SubType GUID (verified Inventor 2025)
SHEET_METAL_SUBTYPE_GUID = "{9C464203-9BAE-11D3-8BAD-0060B0CE6BB4}"

# Localized zh-CN <-> en-US Sheet Metal rule & unfold style aliases
# (verified against Design Data\sheetmetalrules.xml & sheetmetalunfold.xml)
SHEET_METAL_RULE_ALIASES: dict[str, tuple[str, ...]] = {
    "default": ("Default", "默认", "1:Default\n", "1:Default"),
    "默认": ("默认", "Default", "1:Default\n", "1:Default"),
    "default_mm": ("Default_mm", "默认_mm", "1:Default_mm\n", "1:Default_mm"),
    "默认_mm": ("默认_mm", "Default_mm", "1:Default_mm\n", "1:Default_mm"),
}

SHEET_METAL_UNFOLD_ALIASES: dict[str, tuple[str, ...]] = {
    "default_kfactor": ("Default_KFactor", "默认 K 系数", "1:Default_KFactor\n", "1:Default_KFactor"),
    "默认 k 系数": ("默认 K 系数", "Default_KFactor", "1:Default_KFactor\n", "1:Default_KFactor"),
    "bendcompensation": ("BendCompensation", "折弯补偿", "1:BendCompensation\n", "1:BendCompensation"),
    "折弯补偿": ("折弯补偿", "BendCompensation", "1:BendCompensation\n", "1:BendCompensation"),
}

# Locale-independent PropertySet InternalName GUIDs
PROPSET_SUMMARY_INFO = "{F29F85E0-4FF9-1068-AB91-08002B27B3D9}"
PROPSET_DOC_SUMMARY_INFO = "{D5CDD502-2E9C-101B-9397-08002B2CF9AE}"
PROPSET_DESIGN_TRACKING = "{32853F0F-3444-11D1-9E93-0060B03C1CA6}"
PROPSET_USER_DEFINED = "{D5CDD505-2E9C-101B-9397-08002B2CF9AE}"

# Verified PropId mappings per PropertySet
SUMMARY_INFO_PROPS: dict[str, int] = {
    "title": 2,
    "subject": 3,
    "author": 4,
    "keywords": 5,
    "comments": 6,
    "revision": 9,
}

DOC_SUMMARY_PROPS: dict[str, int] = {
    "category": 2,
    "manager": 14,
    "company": 15,
}

DESIGN_TRACKING_PROPS: dict[str, int] = {
    "part_number": 5,
    "material": 20,
    "description": 29,
    "designer": 41,
    "engineer": 42,
    "stock_number": 55,
    "appearance": 72,
}

STANDARD_IPROPERTY_MAP: dict[str, tuple[str, int]] = {
    **{k: (PROPSET_SUMMARY_INFO, v) for k, v in SUMMARY_INFO_PROPS.items()},
    **{k: (PROPSET_DOC_SUMMARY_INFO, v) for k, v in DOC_SUMMARY_PROPS.items()},
    **{k: (PROPSET_DESIGN_TRACKING, v) for k, v in DESIGN_TRACKING_PROPS.items()},
}

# Verified TranslatorAddIn ClientId GUIDs from
# C:\Program Files\Autodesk\Inventor 2025\Bin\Addins\*.addin
TRANSLATOR_ADDINS: dict[str, dict[str, Any]] = {
    "step": {
        "client_id": "{90AF7F40-0C01-11D5-8E83-0010B541CD80}",
        "extensions": [".stp", ".step"],
        "default_ext": ".stp",
        "description": "STEP (ISO 10303)",
    },
    "iges": {
        "client_id": "{90AF7F44-0C01-11D5-8E83-0010B541CD80}",
        "extensions": [".igs", ".iges"],
        "default_ext": ".igs",
        "description": "IGES",
    },
    "sat": {
        "client_id": "{89162634-02B6-11D5-8E80-0010B541CD80}",
        "extensions": [".sat"],
        "default_ext": ".sat",
        "description": "ACIS SAT",
    },
    "stl": {
        "client_id": "{533E9A98-FC3B-11D4-8E7E-0010B541CD80}",
        "extensions": [".stl"],
        "default_ext": ".stl",
        "description": "STL Mesh Export",
    },
    "obj": {
        "client_id": "{f539fb09-fc01-4260-a429-1818b14d6bac}",
        "extensions": [".obj"],
        "default_ext": ".obj",
        "description": "Wavefront OBJ Export",
    },
    "pdf": {
        "client_id": "{0AC6FD96-2F4D-42CE-8BE0-8AEA580399E4}",
        "extensions": [".pdf"],
        "default_ext": ".pdf",
        "description": "PDF Export",
    },
    "dwg": {
        "client_id": "{C24E3AC2-122E-11D5-8E91-0010B541CD80}",
        "extensions": [".dwg"],
        "default_ext": ".dwg",
        "description": "AutoCAD DWG",
    },
    "dxf": {
        "client_id": "{C24E3AC4-122E-11D5-8E91-0010B541CD80}",
        "extensions": [".dxf"],
        "default_ext": ".dxf",
        "description": "AutoCAD DXF",
    },
    "dwf": {
        "client_id": "{0AC6FD95-2F4D-42CE-8BE0-8AEA580399E4}",
        "extensions": [".dwf"],
        "default_ext": ".dwf",
        "description": "Autodesk DWF",
    },
    "dwfx": {
        "client_id": "{0AC6FD97-2F4D-42CE-8BE0-8AEA580399E4}",
        "extensions": [".dwfx"],
        "default_ext": ".dwfx",
        "description": "Autodesk DWFx",
    },
    "gltf": {
        "client_id": "{856E3C5D-A1F4-4B86-A6C0-8B849C0C8BE0}",
        "extensions": [".glb", ".gltf"],
        "default_ext": ".glb",
        "description": "glTF / GLB Export",
    },
    "x_t": {
        "client_id": "{8F9D3571-3CB8-42f7-8AFF-2DB2779C8465}",
        "extensions": [".x_t"],
        "default_ext": ".x_t",
        "description": "Parasolid Text",
    },
    "x_b": {
        "client_id": "{A8F8F8E5-BBAB-4f74-8B1B-AC011251F8AC}",
        "extensions": [".x_b"],
        "default_ext": ".x_b",
        "description": "Parasolid Binary",
    },
    "jt": {
        "client_id": "{16625A0E-F58C-4488-A969-E7EC4F99CACD}",
        "extensions": [".jt"],
        "default_ext": ".jt",
        "description": "JT",
    },
    "usdz": {
        "client_id": "{2F08D88C-E86A-490E-9059-DD97A44020AC}",
        "extensions": [".usdz"],
        "default_ext": ".usdz",
        "description": "USDz Export",
    },
}

# Reverse lookup from ClientId GUID (normalized uppercase) to canonical format/metadata
TRANSLATOR_BY_GUID: dict[str, str] = {
    meta["client_id"].upper(): fmt for fmt, meta in TRANSLATOR_ADDINS.items()
}

# Language code mapping from Inventor registry (e.g. CHS) to Templates folder locale
INVENTOR_LANG_TO_LOCALE: dict[str, str] = {
    "CHS": "zh-CN",
    "CHT": "zh-TW",
    "ENU": "en-US",
    "DEU": "de-DE",
    "FRA": "fr-FR",
    "JPN": "ja-JP",
    "KOR": "ko-KR",
    "ITA": "it-IT",
    "ESP": "es-ES",
    "CSY": "cs-CZ",
    "PLK": "pl-PL",
    "PTB": "pt-BR",
    "RUS": "ru-RU",
}


# ---------------------------------------------------------------------------
# Verified RxInventor.tlb Enum Constants (Inventor 2025, RegistryVersion29.0)
# ---------------------------------------------------------------------------

class DocumentTypeEnum(IntEnum):
    kUnknownDocumentObject = 12289
    kPartDocumentObject = 12290
    kAssemblyDocumentObject = 12291
    kDrawingDocumentObject = 12292
    kPresentationDocumentObject = 12293
    kDesignElementDocumentObject = 12294
    kForeignModelDocumentObject = 12295
    kSATFileDocumentObject = 12296
    kNoDocument = 12297
    kNestingDocument = 12298


class UnitsTypeEnum(IntEnum):
    kUnitlessUnits = 11265
    kDefaultDisplayLengthUnits = 11266
    kDatabaseLengthUnits = 11267
    kCentimeterLengthUnits = 11268
    kMillimeterLengthUnits = 11269
    kMeterLengthUnits = 11270
    kMicronLengthUnits = 11271
    kInchLengthUnits = 11272
    kFootLengthUnits = 11273
    kYardLengthUnits = 11274
    kMileLengthUnits = 11275
    kDefaultDisplayAngleUnits = 11276
    kDatabaseAngleUnits = 11277
    kRadianAngleUnits = 11278
    kDegreeAngleUnits = 11279
    kGradAngleUnits = 11280
    kDefaultDisplayMassUnits = 11281
    kDatabaseMassUnits = 11282
    kKilogramMassUnits = 11283
    kGramMassUnits = 11284
    kSlugMassUnits = 11285
    kLbMassMassUnits = 11286
    kOunceMassUnits = 11287


class HealthStatusEnum(IntEnum):
    kUnknownHealth = 11777
    kUpToDateHealth = 11778
    kOutOfDateHealth = 11779
    kDriverLostHealth = 11780
    kInErrorHealth = 11781
    kDeletedHealth = 11782
    kCannotComputeHealth = 11783
    kSuppressedHealth = 11784
    kBeyondStopNodeHealth = 11785
    kInconsistentHealth = 11786
    kRedundantHealth = 11787
    kNewlyAddedHealth = 11788
    kInvalidLimitsHealth = 11789
    kJointDOFLockedHealth = 11790


class PartFeatureOperationEnum(IntEnum):
    kJoinOperation = 20481
    kCutOperation = 20482
    kIntersectOperation = 20483
    kSurfaceOperation = 20484
    kNewBodyOperation = 20485


class PartFeatureExtentEnum(IntEnum):
    kDistanceExtent = 20737
    kAngleExtent = 20738
    kFullSweepExtent = 20739
    kToNextExtent = 20740
    kToExtent = 20741
    kFromToExtent = 20742
    kThroughAllExtent = 20743


class PartFeatureExtentDirectionEnum(IntEnum):
    kPositiveExtentDirection = 20993
    kNegativeExtentDirection = 20994
    kSymmetricExtentDirection = 20995


class ViewOrientationTypeEnum(IntEnum):
    kDefaultViewOrientation = 10753
    kTopViewOrientation = 10754
    kRightViewOrientation = 10755
    kBackViewOrientation = 10756
    kBottomViewOrientation = 10757
    kLeftViewOrientation = 10758
    kIsoTopRightViewOrientation = 10759
    kIsoTopLeftViewOrientation = 10760
    kIsoBottomRightViewOrientation = 10761
    kIsoBottomLeftViewOrientation = 10762
    kArbitraryViewOrientation = 10763
    kFrontViewOrientation = 10764
    kCurrentViewOrientation = 10765
    kSavedCameraViewOrientation = 10766


class DisplayModeEnum(IntEnum):
    kWireframeRendering = 8706
    kHiddenEdgeRendering = 8707
    kShadedWithHiddenEdgesRendering = 8707
    kShadedRendering = 8708
    kRealisticRendering = 8709
    kShadedWithEdgesRendering = 8710
    kWireframeNoHiddenEdges = 8711
    kWireframeWithHiddenEdgesRendering = 8712


class IOMechanismEnum(IntEnum):
    kUnspecifiedIOMechanism = 13057
    kDataDropIOMechanism = 13058
    kFileBrowseIOMechanism = 13059
    kPasteSpecialIOMechanism = 13060


class BOMViewTypeEnum(IntEnum):
    kModelDataBOMViewType = 62465
    kStructuredBOMViewType = 62466
    kPartsOnlyBOMViewType = 62467


class BOMStructureEnum(IntEnum):
    kDefaultBOMStructure = 51969
    kNormalBOMStructure = 51970
    kPhantomBOMStructure = 51971
    kReferenceBOMStructure = 51972
    kPurchasedBOMStructure = 51973
    kInseparableBOMStructure = 51974
    kVariesBOMStructure = 51975


class ParameterTypeEnum(IntEnum):
    kModelParameter = 11521
    kReferenceParameter = 11522
    kTableParameter = 11523
    kUserParameter = 11524
    kDerivedParameter = 11525
    kFinishParameter = 11526


class ConstraintStatusEnum(IntEnum):
    kFullyConstrainedConstraintStatus = 51713
    kUnderConstrainedConstraintStatus = 51714
    kOverConstrainedConstraintStatus = 51715
    kUnknownConstraintStatus = 51716


class DrawingViewTypeEnum(IntEnum):
    kDefaultDrawingViewType = 10497
    kCustomDrawingViewType = 10498
    kAuxiliaryDrawingViewType = 10499
    kOLEAttachmentDrawingViewType = 10500
    kStandardDrawingViewType = 10501
    kDetailDrawingViewType = 10502
    kSectionDrawingViewType = 10503
    kProjectedDrawingViewType = 10504
    kDraftDrawingViewType = 10505
    kAssociativeDraftDrawingViewType = 10506
    kOverlayDrawingViewType = 10507


class DrawingSheetSizeEnum(IntEnum):
    kDefaultDrawingSheetSize = 9985
    kCustomDrawingSheetSize = 9986
    kADrawingSheetSize = 9987
    kBDrawingSheetSize = 9988
    kCDrawingSheetSize = 9989
    kDDrawingSheetSize = 9990
    kEDrawingSheetSize = 9991
    kFDrawingSheetSize = 9992
    kA0DrawingSheetSize = 9993
    kA1DrawingSheetSize = 9994
    kA2DrawingSheetSize = 9995
    kA3DrawingSheetSize = 9996
    kA4DrawingSheetSize = 9997


class HoleTypeEnum(IntEnum):
    kDrilledHole = 21505
    kCounterSinkHole = 21506
    kCounterBoreHole = 21507
    kSpotFaceHole = 21508


class HolePlacementTypeEnum(IntEnum):
    kSketchPlacementType = 48897
    kLinearPlacementType = 48898
    kConcentricPlacementType = 48899
    kPointPlacementType = 48900


class ChamferDefinitionTypeEnum(IntEnum):
    kDistance = 26881
    kDistanceAndAngle = 26882
    kTwoDistances = 26883


class FilletTypeEnum(IntEnum):
    kEdgeFillet = 61697
    kFaceFillet = 61698
    kFullRoundFillet = 61699


class SurfaceTypeEnum(IntEnum):
    kUnknownSurface = 5889
    kPlaneSurface = 5890
    kCylinderSurface = 5891
    kEllipticalCylinderSurface = 5892
    kConeSurface = 5893
    kEllipticalConeSurface = 5894
    kTorusSurface = 5895
    kSphereSurface = 5896
    kBSplineSurface = 5897


class CurveTypeEnum(IntEnum):
    kUnknownCurve = 5121
    kLineCurve = 5122
    kLineSegmentCurve = 5123
    kCircleCurve = 5124
    kCircularArcCurve = 5125
    kEllipseFullCurve = 5126
    kEllipticalArcCurve = 5127
    kBSplineCurve = 5128
    kPolylineCurve = 5129


class Curve2dTypeEnum(IntEnum):
    kUnknownCurve2d = 5249
    kLineCurve2d = 5250
    kLineSegmentCurve2d = 5251
    kCircleCurve2d = 5252
    kCircularArcCurve2d = 5253
    kEllipseFullCurve2d = 5254
    kEllipticalArcCurve2d = 5255
    kBSplineCurve2d = 5256
    kPolylineCurve2d = 5257


class PointIntentEnum(IntEnum):
    kStartPointIntent = 57857
    kEndPointIntent = 57858
    kMidPointIntent = 57859
    kCenterPointIntent = 57860
    kCircularLeftPointIntent = 57861
    kCircularRightPointIntent = 57862
    kCircularTopPointIntent = 57863
    kCircularBottomPointIntent = 57864
    kAxisStartPointIntent = 57865
    kAxisMidPointIntent = 57866
    kAxisEndPointIntent = 57867
    kPlanarFaceCenterPointIntent = 57868
    kTopLeftPointIntent = 57869
    kTopMiddlePointIntent = 57870
    kTopRightPointIntent = 57871
    kBottomLeftPointIntent = 57872
    kBottomMiddlePointIntent = 57873
    kBottomRightPointIntent = 57874
    kLeftMiddlePointIntent = 57875
    kRightMiddlePointIntent = 57876


class ShellDirectionEnum(IntEnum):
    kInsideShellDirection = 41217
    kOutsideShellDirection = 41218
    kBothSidesShellDirection = 41219


class LoftTypeEnum(IntEnum):
    kRegularLoft = 60929
    kLoftWithRails = 60930
    kLoftWithCenterline = 60931
    kLoftWithAreaGraphSections = 60932


class HelicalShapeDefinitionTypeEnum(IntEnum):
    kPitchAndRevolutionShapeType = 115713
    kPitchAndHeightShapeType = 115714
    kRevolutionAndHeightShapeType = 115715
    kSpiralShapeType = 115716


class DrawingViewStyleEnum(IntEnum):
    kHiddenLineDrawingViewStyle = 32257
    kHiddenLineRemovedDrawingViewStyle = 32258
    kShadedDrawingViewStyle = 32259
    kFromBaseDrawingViewStyle = 32260
    kShadedHiddenLineDrawingViewStyle = 32261


class GeometricCharacteristicEnum(IntEnum):
    kStraightness = 1
    kFlatness = 2
    kCircularity = 4
    kProfileOfAnyLine = 8
    kProfileOfAnySurface = 16
    kAngularity = 32
    kPerpendicularity = 64
    kParallelism = 128
    kPosition = 256
    kConcentricityAndCoaxiality = 512
    kCircularRunout = 1024
    kSymmetry = 2048
    kTotalRunout = 4096
    kCylindricity = 8192


class SurfaceTextureTypeEnum(IntEnum):
    kBasicSurfaceType = 76801
    kMaterialRemovalRequiredSurfaceType = 76802
    kMaterialRemovalProhibitedSurfaceType = 76803


class DimensionTypeEnum(IntEnum):
    kAlignedDimensionType = 60161
    kHorizontalDimensionType = 60162
    kVerticalDimensionType = 60163
    kArcLengthDimensionType = 60164
    kSymmetricDimensionType = 60165
    kDiametricDimensionType = 60166
    kAngularDimensionType = 60169


class AssemblyJointTypeEnum(IntEnum):
    kRigidJointType = 102401
    kRotationalJointType = 102402
    kSlideJointType = 102403
    kCylindricalJointType = 102404
    kPlanarJointType = 102405
    kBallJointType = 102406


class PatternSpacingTypeEnum(IntEnum):
    kDefault = 33537
    kFitted = 33538
    kFitToPathLength = 33539


class HemTypeEnum(IntEnum):
    kSingleHemType = 75265
    kTeardropHemType = 75266
    kRolledHemType = 75267
    kDoubleHemType = 75268


class BendPartTypeEnum(IntEnum):
    kArcLengthAndAngleBendPart = 83457
    kRadiusAndAngleBendPart = 83458
    kRadiusAndArcLengthBendPart = 83459


class TweakTypeEnum(IntEnum):
    kTranslationTweakType = 111105
    kRotationTweakType = 111106
    kTransformTweakType = 111107


class ContentItemTypeEnum(IntEnum):
    kContentCategoryType = 57089
    kContentFamilyType = 57090
    kContentMemberType = 57091


SURFACE_TYPE_NAMES: dict[int, str] = {
    SurfaceTypeEnum.kUnknownSurface: "unknown",
    SurfaceTypeEnum.kPlaneSurface: "planar",
    SurfaceTypeEnum.kCylinderSurface: "cylindrical",
    SurfaceTypeEnum.kEllipticalCylinderSurface: "elliptical_cylinder",
    SurfaceTypeEnum.kConeSurface: "conical",
    SurfaceTypeEnum.kEllipticalConeSurface: "elliptical_cone",
    SurfaceTypeEnum.kTorusSurface: "toroidal",
    SurfaceTypeEnum.kSphereSurface: "spherical",
    SurfaceTypeEnum.kBSplineSurface: "bspline",
}

CURVE_TYPE_NAMES: dict[int, str] = {
    CurveTypeEnum.kUnknownCurve: "unknown",
    CurveTypeEnum.kLineCurve: "line",
    CurveTypeEnum.kLineSegmentCurve: "line",
    CurveTypeEnum.kCircleCurve: "circle",
    CurveTypeEnum.kCircularArcCurve: "arc",
    CurveTypeEnum.kEllipseFullCurve: "ellipse",
    CurveTypeEnum.kEllipticalArcCurve: "elliptical_arc",
    CurveTypeEnum.kBSplineCurve: "bspline",
    CurveTypeEnum.kPolylineCurve: "polyline",
}

CURVE2D_TYPE_NAMES: dict[int, str] = {
    Curve2dTypeEnum.kUnknownCurve2d: "unknown",
    Curve2dTypeEnum.kLineCurve2d: "line",
    Curve2dTypeEnum.kLineSegmentCurve2d: "line",
    Curve2dTypeEnum.kCircleCurve2d: "circle",
    Curve2dTypeEnum.kCircularArcCurve2d: "arc",
    Curve2dTypeEnum.kEllipseFullCurve2d: "ellipse",
    Curve2dTypeEnum.kEllipticalArcCurve2d: "elliptical_arc",
    Curve2dTypeEnum.kBSplineCurve2d: "bspline",
    Curve2dTypeEnum.kPolylineCurve2d: "polyline",
}


# Friendly string mappings for schemas / handlers
DOCUMENT_TYPE_NAMES: dict[int, str] = {
    DocumentTypeEnum.kUnknownDocumentObject: "unknown",
    DocumentTypeEnum.kPartDocumentObject: "part",
    DocumentTypeEnum.kAssemblyDocumentObject: "assembly",
    DocumentTypeEnum.kDrawingDocumentObject: "drawing",
    DocumentTypeEnum.kPresentationDocumentObject: "presentation",
    DocumentTypeEnum.kDesignElementDocumentObject: "design_element",
    DocumentTypeEnum.kForeignModelDocumentObject: "foreign_model",
    DocumentTypeEnum.kSATFileDocumentObject: "sat",
    DocumentTypeEnum.kNoDocument: "none",
    DocumentTypeEnum.kNestingDocument: "nesting",
}

HEALTH_STATUS_NAMES: dict[int, str] = {
    item.value: item.name.removeprefix("k").removesuffix("Health").lower()
    for item in HealthStatusEnum
}

BOM_STRUCTURE_NAMES: dict[int, str] = {
    BOMStructureEnum.kDefaultBOMStructure: "default",
    BOMStructureEnum.kNormalBOMStructure: "normal",
    BOMStructureEnum.kPhantomBOMStructure: "phantom",
    BOMStructureEnum.kReferenceBOMStructure: "reference",
    BOMStructureEnum.kPurchasedBOMStructure: "purchased",
    BOMStructureEnum.kInseparableBOMStructure: "inseparable",
    BOMStructureEnum.kVariesBOMStructure: "varies",
}

PARAMETER_TYPE_NAMES: dict[int, str] = {
    ParameterTypeEnum.kModelParameter: "model",
    ParameterTypeEnum.kReferenceParameter: "reference",
    ParameterTypeEnum.kTableParameter: "table",
    ParameterTypeEnum.kUserParameter: "user",
    ParameterTypeEnum.kDerivedParameter: "derived",
    ParameterTypeEnum.kFinishParameter: "finish",
}

CONSTRAINT_STATUS_NAMES: dict[int, str] = {
    ConstraintStatusEnum.kFullyConstrainedConstraintStatus: "fully_constrained",
    ConstraintStatusEnum.kUnderConstrainedConstraintStatus: "under_constrained",
    ConstraintStatusEnum.kOverConstrainedConstraintStatus: "over_constrained",
    ConstraintStatusEnum.kUnknownConstraintStatus: "unknown",
}

VIEW_ORIENTATION_MAP: dict[str, int] = {
    "iso_top_right": ViewOrientationTypeEnum.kIsoTopRightViewOrientation,
    "iso_top_left": ViewOrientationTypeEnum.kIsoTopLeftViewOrientation,
    "front": ViewOrientationTypeEnum.kFrontViewOrientation,
    "back": ViewOrientationTypeEnum.kBackViewOrientation,
    "top": ViewOrientationTypeEnum.kTopViewOrientation,
    "bottom": ViewOrientationTypeEnum.kBottomViewOrientation,
    "left": ViewOrientationTypeEnum.kLeftViewOrientation,
    "right": ViewOrientationTypeEnum.kRightViewOrientation,
}

# Origin work plane indices in Inventor PartComponentDefinition.WorkPlanes (locale-independent)
ORIGIN_WORKPLANE_INDICES: dict[str, int] = {
    "YZ": 1,
    "XZ": 2,
    "XY": 3,
}


# ---------------------------------------------------------------------------
# Runtime Settings Loaded From Environment Variables
# ---------------------------------------------------------------------------

def _parse_float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be a float, got {raw!r}") from exc
    if val <= 0:
        raise ValueError(f"Environment variable {name} must be > 0, got {val}")
    return val


def _parse_allowed_roots(raw: str | None) -> list[Path]:
    if not raw or not raw.strip():
        return []
    roots: list[Path] = []
    for item in raw.split(";"):
        cleaned = item.strip()
        if cleaned:
            roots.append(Path(cleaned).expanduser().resolve(strict=False))
    return roots


@dataclass(slots=True)
class Settings:
    """Server and COM bridge configuration settings."""

    mode: Literal["attach_or_launch", "isolated"] = "attach_or_launch"
    allowed_roots: list[Path] = field(default_factory=list)
    lock_dir: Path = field(
        default_factory=lambda: Path(tempfile.gettempdir()) / "inventor_mcp_locks"
    )
    startup_timeout_s: float = 90.0
    op_timeout_s: float = 60.0
    heavy_timeout_s: float = 180.0
    bin_dir: Path = DEFAULT_INVENTOR_BIN_DIR

    @property
    def inventor_exe(self) -> Path:
        return self.bin_dir / "Inventor.exe"


def load_settings() -> Settings:
    """Load settings from ``INVENTOR_MCP_*`` environment variables."""
    raw_mode = (os.getenv("INVENTOR_MCP_MODE") or "attach_or_launch").strip().lower()
    if raw_mode not in ("attach_or_launch", "isolated"):
        raise ValueError(
            f"INVENTOR_MCP_MODE must be 'attach_or_launch' or 'isolated', got {raw_mode!r}"
        )
    mode: Literal["attach_or_launch", "isolated"] = raw_mode  # type: ignore[assignment]

    allowed_roots = _parse_allowed_roots(os.getenv("INVENTOR_MCP_ALLOWED_ROOTS"))

    raw_lock_dir = os.getenv("INVENTOR_MCP_LOCK_DIR")
    if raw_lock_dir and raw_lock_dir.strip():
        lock_dir = Path(raw_lock_dir.strip()).expanduser().resolve(strict=False)
    else:
        lock_dir = Path(tempfile.gettempdir()) / "inventor_mcp_locks"

    raw_bin_dir = os.getenv("INVENTOR_MCP_BIN_DIR")
    bin_dir = (
        Path(raw_bin_dir.strip()).expanduser().resolve(strict=False)
        if raw_bin_dir and raw_bin_dir.strip()
        else DEFAULT_INVENTOR_BIN_DIR
    )

    return Settings(
        mode=mode,
        allowed_roots=allowed_roots,
        lock_dir=lock_dir,
        startup_timeout_s=_parse_float_env("INVENTOR_MCP_STARTUP_TIMEOUT_S", 90.0),
        op_timeout_s=_parse_float_env("INVENTOR_MCP_OP_TIMEOUT_S", 60.0),
        heavy_timeout_s=_parse_float_env("INVENTOR_MCP_HEAVY_TIMEOUT_S", 180.0),
        bin_dir=bin_dir,
    )


# ---------------------------------------------------------------------------
# Non-COM Registry & Filesystem Probing
# ---------------------------------------------------------------------------

def _read_reg_values(root: Any, subkey: str) -> dict[str, Any]:
    if winreg is None:
        return {}
    result: dict[str, Any] = {}
    try:
        with winreg.OpenKey(root, subkey) as key:
            idx = 0
            while True:
                try:
                    name, val, _ = winreg.EnumValue(key, idx)
                    result[name] = val
                    idx += 1
                except OSError:
                    break
    except OSError:
        return {}
    return result


def _discover_templates(templates_root: Path, locale: str | None) -> tuple[str | None, dict[str, str]]:
    """Locate the effective templates root and canonical template files."""
    if not templates_root.exists():
        return None, {}

    # Prefer locale subfolder if present (e.g. Templates\zh-CN\)
    effective_root = templates_root
    if locale and (templates_root / locale).is_dir():
        effective_root = templates_root / locale
    else:
        for child in sorted(templates_root.iterdir()):
            if child.is_dir() and (child / "Standard.ipt").exists():
                effective_root = child
                break

    candidates: dict[str, list[str]] = {
        "part": [r"Metric\Standard (mm).ipt", "Standard.ipt"],
        "assembly": [r"Metric\Standard (mm).iam", "Standard.iam"],
        "drawing": [r"Metric\GB.idw", r"Metric\ISO.idw", "Standard.idw"],
        "drawing_iso": [r"Metric\ISO.idw", r"Metric\GB.idw", "Standard.idw"],
        "drawing_dwg": [r"Metric\GB.dwg", r"Metric\ISO.dwg", "Standard.dwg"],
        "sheet_metal": [r"Metric\Sheet Metal (mm).ipt", "Sheet Metal.ipt"],
        "presentation": [r"Metric\Standard (mm).ipn", "Standard.ipn"],
        "weldment": [r"Metric\Weldment (GB).iam", r"Metric\Weldment (ISO).iam", "Weldment.iam"],
    }

    found: dict[str, str] = {}
    for key, rel_list in candidates.items():
        for rel in rel_list:
            candidate = effective_root / rel
            if candidate.is_file():
                found[key] = str(candidate)
                break
    return str(effective_root), found


def _scan_addin_translators(bin_dir: Path) -> list[dict[str, Any]]:
    """Parse local ``Addins\\*.addin`` manifests for TranslatorAddIns without starting COM."""
    addins_dir = bin_dir / "Addins"
    if not addins_dir.is_dir():
        return []

    items: list[dict[str, Any]] = []
    for path_str in sorted(glob.glob(str(addins_dir / "**" / "*.addin"), recursive=True)):
        try:
            root = ET.parse(path_str).getroot()
        except Exception:
            continue
        if root.attrib.get("Type") != "Translator":
            continue
        client_id = (root.findtext("ClassId") or root.findtext("ClientId") or "").strip()
        display_name = (root.findtext("DisplayName") or "").strip()
        fmt = TRANSLATOR_BY_GUID.get(client_id.upper())
        extensions = TRANSLATOR_ADDINS[fmt]["extensions"] if fmt else []
        items.append(
            {
                "name": display_name or (fmt or Path(path_str).stem),
                "format": fmt,
                "client_id": client_id,
                "extensions": list(extensions),
                "activated": False,
            }
        )
    return items


def probe_local_installation(
    bin_dir: Path | None = None,
    include_templates: bool = True,
    include_translators: bool = True,
) -> dict[str, Any]:
    """Inspect local Inventor 2025 registry, templates, and addins without launching COM."""
    resolved_bin = bin_dir or DEFAULT_INVENTOR_BIN_DIR
    hklm_reg = _read_reg_values(winreg.HKEY_LOCAL_MACHINE, INVENTOR_REGISTRY_KEY) if winreg else {}
    hkcu_reg = _read_reg_values(winreg.HKEY_CURRENT_USER, INVENTOR_REGISTRY_KEY) if winreg else {}
    file_prefs = (
        _read_reg_values(winreg.HKEY_LOCAL_MACHINE, INVENTOR_FILE_PREFS_SUBKEY) if winreg else {}
    )
    curr_ver = (
        _read_reg_values(winreg.HKEY_LOCAL_MACHINE, INVENTOR_CURRENT_VERSION_KEY) if winreg else {}
    )

    if not resolved_bin.exists() and hklm_reg.get("InventorLocation"):
        resolved_bin = Path(str(hklm_reg["InventorLocation"]))

    exe_path = resolved_bin / "Inventor.exe"
    exe_exists = exe_path.is_file()

    lang_code = str(hkcu_reg.get("CurrentLanguage") or hklm_reg.get("DefaultLanguage") or "")
    locale = INVENTOR_LANG_TO_LOCALE.get(lang_code.upper()) if lang_code else None

    product_ver = str(hklm_reg.get("ProductVersion") or "")
    ubi = curr_ver.get("UBI")
    major, minor, build = 29, 0, 0
    if product_ver:
        parts = product_ver.split(".")
        try:
            major = int(parts[0])
            minor = int(parts[1]) if len(parts) > 1 else 0
            if ubi is not None:
                build = int(ubi)
            elif len(parts) > 2:
                build = int(parts[2])
        except (ValueError, TypeError):
            pass

    template_dir_raw = str(file_prefs.get("TemplateDir") or DEFAULT_TEMPLATES_ROOT)
    templates_root = Path(template_dir_raw)
    effective_templates_path, templates = (
        _discover_templates(templates_root, locale)
        if include_templates
        else (str(templates_root / locale) if locale else str(templates_root), {})
    )

    translators = _scan_addin_translators(resolved_bin) if include_translators else []

    return {
        "installed": bool(exe_exists and hklm_reg),
        "bin_dir": str(resolved_bin),
        "inventor_exe_exists": exe_exists,
        "product_name": str(hklm_reg.get("ProductName") or "Autodesk Inventor 2025"),
        "version": {
            "display": "2025" if major == 29 else str(major),
            "product_version": product_ver or None,
            "major": major,
            "minor": minor,
            "build": build,
            "registry_version": str(curr_ver.get("RegistryVersion") or "RegistryVersion29.0"),
        },
        "locale": locale or lang_code or None,
        "language_code": lang_code or None,
        "drawing_standard": hklm_reg.get("DrawingStandard"),
        "measurement_unit": hklm_reg.get("MeasurementUnit"),
        "templates_path": effective_templates_path,
        "templates": templates,
        "active_project": None,
        "translators": translators,
    }
