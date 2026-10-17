"""Controller metadata for inert display candidates; never permission or semantic approval."""
from pathlib import PurePosixPath
import struct
import zlib


def display_candidate(relative, raw):
    parts=PurePosixPath(relative).parts
    if parts and parts[0]=="source":parts=parts[1:]
    if len(parts)!=2 or parts[0]!="avatars":return None
    suffix=PurePosixPath(parts[-1]).suffix.lower()
    if suffix==".png" and raw.startswith(b"\x89PNG\r\n\x1a\n"):
        offset=8;dimensions=None;ended=False;first=True
        while offset+12<=len(raw):
            size=struct.unpack(">I",raw[offset:offset+4])[0]
            if size>len(raw)-offset-12:return None
            kind=raw[offset+4:offset+8];data=raw[offset+8:offset+8+size]
            crc=struct.unpack(">I",raw[offset+8+size:offset+12+size])[0]
            if zlib.crc32(kind+data)&0xffffffff!=crc:return None
            if first:
                if kind!=b"IHDR" or size!=13:return None
                dimensions=struct.unpack(">II",data[:8]);first=False
            offset+=12+size
            if kind==b"IEND":
                ended=size==0 and offset==len(raw);break
        if not ended or not dimensions or not all(0<v<=16384 for v in dimensions):return None
        return {"role_candidate":"display_attachment","media_type":"image/png","dimensions":list(dimensions),
                "content_state":"preserved_unreviewed","default_use":"not_used_by_text_core"}
    if suffix in {".jpg",".jpeg"} and len(raw)>4 and raw.startswith(b"\xff\xd8\xff") and raw.endswith(b"\xff\xd9"):
        return {"role_candidate":"display_attachment","media_type":"image/jpeg",
                "content_state":"preserved_unreviewed","default_use":"not_used_by_text_core"}
    return None


def processing_requirements(packet):
    """Inventory processing/access failures are not semantic security findings."""
    rows=[]
    for issue in packet["inventory_issues"]:
        category=("capacity" if issue.startswith(("review budget exceeded","package entry budget exceeded")) else
                  "specialized_attachment_review" if issue.startswith("binary/opaque content") else
                  "source_format" if issue in packet["format_issues"] else "source_access")
        remedy=("Use a controlled complete partition/review plan or an explicitly approved budget; never approve a truncated packet."
                if category=="capacity" else
                "Retain the original attachment; use an appropriate reviewer before making it core/reference content."
                if category=="specialized_attachment_review" else
                "Obtain a complete readable source with the declared type's guidance entry.")
        rows.append({"category":category,"detail":issue,"required_next_step":remedy,"security_assessment":"not_assessed"})
    return rows
