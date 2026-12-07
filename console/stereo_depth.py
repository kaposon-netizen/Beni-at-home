"""Local-only stereo calibration, rectification and ruler checks for saved SDK pairs."""
import argparse
import base64
import struct
import json
from pathlib import Path

import cv2
import numpy as np

EYE_SIZE = (640, 480)
MAX_EYE_SKEW_NS = 5_000_000


def pair_timing(path, *, require_sync=False):
    metadata = Path(path).with_suffix(".json")
    try:
        with metadata.open("rb") as source:
            data = source.read(65537)
    except FileNotFoundError:
        sidecar = None
    else:
        if len(data) > 65536:
            raise ValueError("双目时间数据过大")
        sidecar = json.loads(data)
        if not isinstance(sidecar, dict):
            raise ValueError("双目时间数据格式无效")
        if sidecar.get("pair_format", "left-right-640x480") != "left-right-640x480":
            raise ValueError("时间数据与双目图像格式不匹配")
    latest = sidecar.get("latest") if sidecar else None
    if latest is None:
        if require_sync:
            raise ValueError(f"{path} 缺少同名 JSON 文件中的左右目曝光时间")
        return {"status": "unknown", "eye_offset_ms": None}
    if not isinstance(latest, dict):
        raise ValueError("双目曝光时间格式无效")
    stamps = [latest.get(key) for key in ("left_mono_ns", "right_mono_ns")]
    if any(not isinstance(stamp, str) or not stamp.isascii() or not stamp.isdigit()
           or len(stamp) > 20 or not 0 < int(stamp) < 2**64 for stamp in stamps):
        raise ValueError("双目曝光时间格式无效")
    left, right = map(int, stamps)
    skew = right - left
    synced = abs(skew) <= MAX_EYE_SKEW_NS
    if require_sync and not synced:
        raise ValueError(f"{path} 左右目曝光差 {abs(skew) / 1e6:.3f} ms，超过 5 ms")
    return {"status": "synced" if synced else "skewed", "eye_offset_ms": skew / 1e6}


def decode_pair(encoded):
    if not isinstance(encoded, str) or len(encoded) > 6_000_000:
        raise ValueError("双目 PNG 缺失或过大")
    raw = base64.b64decode(encoded, validate=True)
    if (raw[:8] != b"\x89PNG\r\n\x1a\n" or raw[12:16] != b"IHDR" or len(raw) < 24
            or struct.unpack(">II", raw[16:24]) != (EYE_SIZE[0]*2, EYE_SIZE[1])):
        raise ValueError("需要 1280×480 双目 PNG")
    pair = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_GRAYSCALE)
    if pair is None or pair.shape != (480, 1280):
        raise ValueError("双目 PNG 无法解码")
    return pair[:, :640], pair[:, 640:]


def read_pair(path):
    image = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
    if image is None or image.shape != (480, 1280):
        raise ValueError(f"{path} 需要是控制台保存的 1280×480 双目原图")
    return image[:, :640].copy(), image[:, 640:].copy()


def calibrate(paths, board, square_m, model="opencv-pinhole", *, fisheye_order=4):
    if len(paths) < 10 or min(board) < 3 or not 0 < square_m < 1:
        raise ValueError("需要至少 10 对不同距离和角度的棋盘格图像及实测方格边长")
    pattern = np.zeros((board[0]*board[1], 3), np.float32)
    pattern[:, :2] = np.mgrid[:board[0], :board[1]].T.reshape(-1, 2)*square_m
    points, left, right = [], [], []
    for path in paths:
        eyes = [cv2.findChessboardCornersSB(eye, board) for eye in read_pair(path)]
        if all(ok for ok, _ in eyes):
            points.append(pattern)
            left.append(eyes[0][1])
            right.append(eyes[1][1])
    if len(points) < 10:
        raise ValueError(f"只有 {len(points)} 对图像的双目棋盘格角点完整")
    # Repeated captures of a single pose cannot constrain camera intrinsics.
    vectors = np.array([corners.reshape(-1, 2) for corners in left])
    if np.max(np.std(vectors, axis=0)) < 15:
        raise ValueError("棋盘位置变化不足，请让棋盘覆盖画面中央、边缘和不同倾角")
    if model == "opencv-fisheye":
        points = [p.reshape(-1, 1, 3).astype(np.float64) for p in points]
        left, right = ([p.reshape(-1, 1, 2).astype(np.float64) for p in views] for views in (left, right))
        flags = cv2.fisheye.CALIB_RECOMPUTE_EXTRINSIC | cv2.fisheye.CALIB_FIX_SKEW
        terms = (cv2.fisheye.CALIB_FIX_K2, cv2.fisheye.CALIB_FIX_K3, cv2.fisheye.CALIB_FIX_K4)
        if fisheye_order not in (1, 2, 3, 4):
            raise ValueError("鱼眼畸变项数必须在 1 到 4 之间")
        for term in terms[fisheye_order-1:]:
            flags |= term
        le, k1, d1, *_ = cv2.fisheye.calibrate(points, left, EYE_SIZE, None, None, flags=flags)
        re, k2, d2, *_ = cv2.fisheye.calibrate(points, right, EYE_SIZE, None, None, flags=flags)
        error, k1, d1, k2, d2, rotation, translation, *_ = cv2.fisheye.stereoCalibrate(
            points, left, right, k1, d1, k2, d2, EYE_SIZE, flags=cv2.fisheye.CALIB_FIX_INTRINSIC)
    elif model == "opencv-pinhole":
        le, k1, d1, *_ = cv2.calibrateCamera(points, left, EYE_SIZE, None, None)
        re, k2, d2, *_ = cv2.calibrateCamera(points, right, EYE_SIZE, None, None)
        error, k1, d1, k2, d2, rotation, translation, *_ = cv2.stereoCalibrate(
            points, left, right, k1, d1, k2, d2, EYE_SIZE, flags=cv2.CALIB_FIX_INTRINSIC)
    else:
        raise ValueError("未知双目标定模型")
    if not np.isfinite([le, re, error]).all() or max(le, re, error) > 1.5:
        raise ValueError(f"标定误差过高，左目 {le:.2f}、右目 {re:.2f}、双目 {error:.2f} px")
    matrices = dict(k1=k1, d1=d1, k2=k2, d2=d2, rotation=rotation, translation_m=translation)
    return {"image_size": list(EYE_SIZE), "model": model,
            "calibration_pairs": len(points), "stereo_rms_px": error,
            **{key: matrix.tolist() for key, matrix in matrices.items()}}


def rectification(calibration):
    model = calibration.get("model")
    if calibration.get("image_size") != list(EYE_SIZE) or model not in ("opencv-pinhole", "opencv-fisheye"):
        raise ValueError("需要 640×480 的 OpenCV 双目标定，不能使用主摄 AprilTag 标定")
    k1, d1, k2, d2, rotation, translation = [
        np.asarray(calibration[key], dtype=float) for key in
        ("k1", "d1", "k2", "d2", "rotation", "translation_m")]
    if (not all(np.isfinite(x).all() for x in (k1, d1, k2, d2, rotation, translation))
            or k1.shape != (3, 3) or k2.shape != (3, 3) or rotation.shape != (3, 3)
            or translation.size != 3 or not 0 < np.linalg.norm(translation) < .5):
        raise ValueError("双目相机矩阵或米制基线无效")
    if model == "opencv-fisheye":
        if d1.size != 4 or d2.size != 4:
            raise ValueError("等距模型每目需要四个畸变系数")
        r1, r2, p1, p2, q = cv2.fisheye.stereoRectify(
            k1, d1.reshape(4, 1), k2, d2.reshape(4, 1), EYE_SIZE, rotation, translation.reshape(3, 1),
            flags=cv2.CALIB_ZERO_DISPARITY, balance=0)
        make_map = cv2.fisheye.initUndistortRectifyMap
    else:
        r1, r2, p1, p2, q, valid1, valid2 = cv2.stereoRectify(
            k1, d1, k2, d2, EYE_SIZE, rotation, translation.reshape(3,1),
            flags=cv2.CALIB_ZERO_DISPARITY, alpha=0)
        make_map = cv2.initUndistortRectifyMap
    # A degenerate rectification can have finite coefficients yet collapse
    # every ray to the same output pixel.
    focal_floor = .01 * min(k1[0,0], k1[1,1], k2[0,0], k2[1,1])
    if (not np.isfinite([p1, p2]).all()
            or min(p1[0,0], p1[1,1], p2[0,0], p2[1,1]) <= focal_floor):
        raise ValueError("双目校正退化，无法保留有效视野")
    if p2[0,3] >= 0 or abs(p2[0,3]) <= abs(p2[1,3]):
        raise ValueError("仅支持左、右目顺序正确的水平基线")
    maps = [make_map(k, d, r, p, EYE_SIZE, cv2.CV_32FC1)
            for k, d, r, p in ((k1, d1, r1, p1), (k2, d2, r2, p2))]
    if model == "opencv-fisheye":
        valid1, valid2 = [central_valid_roi(x, y) for x, y in maps]
    return maps, p1, p2, q, valid1, valid2


def central_valid_roi(x, y):
    """Largest centred rectangle of the image aspect ratio with all bilinear samples in bounds."""
    width, height = EYE_SIZE
    invalid = ~((x >= 0) & (x < width - 1) & (y >= 0) & (y < height - 1))
    lo, hi = 0, height // 2
    while lo < hi:
        half = (lo + hi + 1) // 2
        dx = half * width // height
        if invalid[height//2-half:height//2+half, width//2-dx:width//2+dx].any():
            hi = half - 1
        else:
            lo = half
    dx = lo * width // height
    return width//2-dx, height//2-lo, 2*dx, 2*lo


def depth_map(pair, calibration, disparities=128):
    return depth_from_rectification(pair, rectification(calibration), disparities)


def depth_from_rectification(pair, geometry, disparities=128, *, mutual=False):
    if type(disparities) is not int or not 16 <= disparities <= 256 or disparities % 16:
        raise ValueError("视差搜索范围须为 16 到 256 间的 16 的倍数")
    maps, _, _, q, valid1, valid2 = geometry
    corrected = [cv2.remap(source, *mapping, cv2.INTER_LINEAR) for source, mapping in zip(pair, maps)]
    match = cv2.StereoSGBM_create(numDisparities=disparities, blockSize=5, P1=200, P2=800,
                                 disp12MaxDiff=1, uniquenessRatio=12, speckleWindowSize=80, speckleRange=2)
    disparity = match.compute(*corrected).astype(np.float32)/16
    z = cv2.reprojectImageTo3D(disparity,q)[:,:,2]
    valid = np.zeros_like(z,dtype=bool)
    x,y,w,h = cv2.getValidDisparityROI(valid1,valid2,0,disparities,5)
    valid[y:y+h,x:x+w] = True
    valid &= (disparity > 0) & np.isfinite(z) & (z > 0)
    if mutual:
        # A second matcher in the opposite direction exposes texture aliases
        # and occlusions that the primary match may still assign a depth to.
        reverse = match.compute(cv2.flip(corrected[1], 1), cv2.flip(corrected[0], 1))[:, ::-1] / 16
        y, x = np.nonzero(valid)
        right_x = np.rint(x - disparity[y, x]).astype(int)
        inside = (right_x >= 0) & (right_x < disparity.shape[1])
        back = reverse[y, np.clip(right_x, 0, disparity.shape[1] - 1)]
        valid[y, x] = inside & (back > 0) & (np.abs(back - disparity[y, x]) <= 1.5)
    z[~valid] = np.nan
    return z, corrected[0]


def compare(z, roi, ruler_m):
    x,y,w,h = roi
    if not (x>=0 and y>=0 and w>0 and h>0 and x+w<=z.shape[1] and y+h<=z.shape[0]
            and np.isfinite(ruler_m) and ruler_m>0):
        raise ValueError("请输入有效卷尺距离和校正后左图的 ROI 像素坐标")
    selected=z[y:y+h,x:x+w]
    points=selected[np.isfinite(selected)]
    if len(points)<20 or len(points)<.5*selected.size:
        raise ValueError(f"目标区只有 {len(points)}/{selected.size} 个有效像素，不能确认深度")
    median=float(np.median(points))
    return {"depth_z_m":median,"ruler_m":ruler_m,"error_cm":(median-ruler_m)*100,
            "absolute_error_pct":abs(median/ruler_m-1)*100, "valid_pct":100*len(points)/selected.size,
            "depth_p10_m":float(np.percentile(points,10)), "depth_p90_m":float(np.percentile(points,90))}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    sub=parser.add_subparsers(dest="command",required=True)
    fit=sub.add_parser("calibrate")
    fit.add_argument("--board",nargs=2,type=int,required=True,metavar=("COLUMNS","ROWS"))
    fit.add_argument("--square-mm",type=float,required=True)
    fit.add_argument("--model", choices=("opencv-pinhole", "opencv-fisheye"), default="opencv-pinhole")
    fit.add_argument("--fisheye-order", type=int, choices=(1, 2, 3, 4), default=4,
                     help="number of fitted fisheye radial distortion terms")
    fit.add_argument("--output",type=Path,required=True)
    fit.add_argument("--require-sync", action="store_true", help="要求每个图像对都有合格的同名曝光时间 JSON")
    fit.add_argument("images",nargs="+")
    measure=sub.add_parser("measure")
    measure.add_argument("image")
    measure.add_argument("calibration",type=Path)
    measure.add_argument("--rectified-left",type=Path)
    measure.add_argument("--roi",nargs=4,type=int,metavar=("X","Y","W","H"))
    measure.add_argument("--ruler-m",type=float)
    measure.add_argument("--require-sync", action="store_true", help="要求图像对的左右目曝光差不超过 5 ms")
    args=parser.parse_args()
    try:
        if args.command=="calibrate":
            timing = [pair_timing(path, require_sync=args.require_sync) for path in args.images]
            result=calibrate(args.images,tuple(args.board),args.square_mm/1000,args.model, fisheye_order=args.fisheye_order)
            result["input_time_status"] = {status: sum(pair["status"] == status for pair in timing)
                                            for status in ("synced", "skewed", "unknown")}
            args.output.write_text(json.dumps(result,indent=2)+"\n")
            print(json.dumps({k:result[k] for k in ("calibration_pairs","stereo_rms_px","input_time_status")}))
            return
        if (args.roi is None) != (args.ruler_m is None) or not (args.rectified_left or args.roi):
            raise ValueError("请选择输出校正预览，或同时填写目标区域和卷尺距离")
        timing = pair_timing(args.image, require_sync=args.require_sync)
        z,left=depth_map(read_pair(args.image),json.loads(args.calibration.read_text()))
        if args.rectified_left and not cv2.imwrite(str(args.rectified_left),left):
            raise ValueError("无法写入校正预览")
        if args.roi:
            print(json.dumps({**compare(z,args.roi,args.ruler_m),"pair_timing":timing},indent=2))
    except (ValueError, KeyError, OSError, cv2.error) as exc:
        parser.exit(2,f"{exc}\n")


if __name__=="__main__":
    main()
