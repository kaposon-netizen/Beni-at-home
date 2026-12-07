import CoreGraphics
import CoreML
import CoreVideo
import Foundation
import Vision
import ImageIO

// Persistent local detector. Input: big-endian uint32 JPEG length + JPEG bytes.
// Output: one JSON line. No images, identities, or face embeddings are stored.
let input = FileHandle.standardInput
func readExactly(_ count: Int) -> Data? {
    var data = Data()
    while data.count < count {
        guard let part = try? input.read(upToCount: count-data.count), !part.isEmpty else { return nil }
        data.append(part)
    }
    return data
}
func box(_ rectangle: CGRect, _ confidence: Float) -> [String: Any] {
    return ["x": rectangle.minX, "y": 1-rectangle.maxY, "w": rectangle.width,
            "h": rectangle.height, "confidence": confidence]
}
func packet() -> Data? {
    guard let header = readExactly(4) else { return nil }
    let count = header.reduce(0) { ($0 << 8) | Int($1) }
    guard (4...1_048_576).contains(count) else { return nil }
    return readExactly(count)
}
func image(_ jpeg: Data) throws -> CGImage {
    guard let source = CGImageSourceCreateWithData(jpeg as CFData, nil),
          let decoded = CGImageSourceCreateImageAtIndex(source, 0, nil) else {
        throw CocoaError(.fileReadCorruptFile)
    }
    return decoded
}
func faceBoxes(_ request: VNDetectFaceRectanglesRequest) -> [[String:Any]] {
    (request.results ?? []).filter { $0.confidence >= 0.65 }.prefix(5).map { face in
        var result = box(face.boundingBox, face.confidence)
        if let yaw = face.yaw?.doubleValue, yaw.isFinite { result["yaw"] = yaw }
        return result
    }
}
let arguments = Array(CommandLine.arguments.dropFirst())
let flowOnly = arguments == ["--flow"]
let showcaseOnly = arguments == ["--showcase"]
let yolo: VNCoreMLRequest? = try {
    guard arguments.count == 2, arguments[0] == "--follow-model" else { return nil }
    let config = MLModelConfiguration()
    config.computeUnits = .cpuAndNeuralEngine
    let model = try MLModel(contentsOf: URL(fileURLWithPath: arguments[1]), configuration: config)
    let request = try VNCoreMLRequest(model: VNCoreMLModel(for: model))
    request.imageCropAndScaleOption = .scaleFill
    return request
}()
func subjectBoxes(_ request: VNCoreMLRequest) throws -> [[String:Any]] {
    guard let observation = request.results?.first as? VNCoreMLFeatureValueObservation,
          let array = observation.featureValue.multiArrayValue else { throw CocoaError(.fileReadCorruptFile) }
    let shape = array.shape.map { $0.intValue }
    guard shape.count == 3, shape[0] == 1, shape[2] == 6 else { throw CocoaError(.fileReadCorruptFile) }
    var result = [[String:Any]]()
    for index in 0..<shape[1] {
        func at(_ column: Int) -> Double { array[[0, NSNumber(value: index), NSNumber(value: column)]].doubleValue }
        let confidence = at(4)
        guard at(5) == 0, confidence >= 0.25 else { continue }
        let left = min(1, max(0, at(0)/640)), top = min(1, max(0, at(1)/640))
        let right = min(1, max(0, at(2)/640)), bottom = min(1, max(0, at(3)/640))
        guard left < right, top < bottom else { continue }
        result.append(["x":left,"y":top,"w":right-left,"h":bottom-top,"confidence":confidence])
        if result.count == 5 { break }
    }
    return result
}
func bodyPoints(_ request: VNDetectHumanBodyPoseRequest) -> [[String:[Double]]] {
    let joints: [(String, VNHumanBodyPoseObservation.JointName)] = [
        ("neck", .neck), ("left_shoulder", .leftShoulder), ("right_shoulder", .rightShoulder),
        ("left_wrist", .leftWrist), ("right_wrist", .rightWrist)
    ]
    return (request.results ?? []).prefix(5).map { person in
        var points: [String:[Double]] = [:]
        for (name, joint) in joints {
            if let p = try? person.recognizedPoint(joint), p.confidence >= 0.45 {
                points[name] = [p.location.x, 1-p.location.y]
            }
        }
        return points
    }
}

// Fast positive evidence for one clear way of presenting a work: someone faces
// the camera, points to an item, and an open second hand supports that same item.
// Ambiguous poses and unrecognised items go to the usual semantic reviewer.
func showcaseEvidence(_ handler: VNImageRequestHandler, faces: VNDetectFaceRectanglesRequest) throws -> [String:Any] {
    let visible = (faces.results ?? []).filter { $0.confidence >= 0.65 }
    guard !visible.isEmpty else { return [:] }
    let hands = VNDetectHumanHandPoseRequest()
    hands.maximumHandCount = 5
    try handler.perform([hands])
    let observations = hands.results ?? []
    // Downcast faces alone say little. Require hands also visibly working well
    // below those faces, with the fingers directed down at their own workspace.
    let workingLow = observations.filter { hand in
        guard let finger = try? hand.recognizedPoint(.indexTip),
              let base = try? hand.recognizedPoint(.indexMCP),
              finger.confidence >= 0.45, base.confidence >= 0.45,
              finger.location.y < base.location.y - 0.025 else { return false }
        return visible.allSatisfy {
            finger.location.y < $0.boundingBox.minY - $0.boundingBox.height * 0.8
        }
    }
    let pitches = visible.compactMap { $0.pitch?.doubleValue }
    if pitches.count == visible.count, pitches.allSatisfy({ $0 > 0.15 }),
       pitches.contains(where: { $0 > 0.35 }), workingLow.count >= 2 {
        return ["showcase_exclude":"working_below"]
    }
    guard observations.count >= 2, let face = visible.first(where: {
        abs($0.yaw?.doubleValue ?? 10) < 0.4 && abs($0.pitch?.doubleValue ?? 10) < 0.32
    }) else { return [:] }
    typealias Joint = VNHumanHandPoseObservation.JointName
    func point(_ hand: VNHumanHandPoseObservation, _ joint: Joint, _ threshold: Float = 0.5) -> CGPoint? {
        guard let value = try? hand.recognizedPoint(joint), value.confidence >= threshold else { return nil }
        return value.location
    }
    let fw = face.boundingBox.width, fh = face.boundingBox.height
    var indicatedRegion: [Double]?
    for (index, hand) in observations.enumerated() {
        guard let tip = point(hand,.indexTip), let base = point(hand,.indexMCP),
              let middle = point(hand,.middleTip), let middleBase = point(hand,.middleMCP) else { continue }
        let dx = tip.x-base.x, length = abs(dx)
        guard length > fw*0.28, abs(tip.y-base.y) < length*0.65,
              hypot(middle.x-middleBase.x, middle.y-middleBase.y) < length*0.6 else { continue }
        for (other, support) in observations.enumerated() where other != index {
            // An item resting on the palm can partly occlude a fingertip. Require
            // two extended fingers plus an independently classified object above.
            guard let finger = point(support,.indexTip,0.32), let knuckle = point(support,.indexMCP,0.32),
                  let second = point(support,.middleTip,0.32), let secondBase = point(support,.middleMCP,0.32) else { continue }
            let reach = finger.x-knuckle.x
            guard abs(reach) > fw*0.23, (second.x-secondBase.x)*reach > 0,
                  abs(finger.y-knuckle.y) < abs(reach), abs(second.x-finger.x) < fw*0.55 else { continue }
            let x = (finger.x+knuckle.x)/2, bottom = (finger.y+knuckle.y)/2
            let ahead = (x-tip.x)*(dx.sign == .minus ? -1.0 : 1.0)
            guard ahead > 0, ahead < fw*1.7, tip.y-bottom > fh*0.25, tip.y-bottom < fh*2.2 else { continue }
            let roi = CGRect(x:x-fw*0.8,y:bottom-fh*0.08,width:fw*1.6,height:fh*2.9)
                .intersection(CGRect(x:0,y:0,width:1,height:1))
            guard roi.width >= fw, roi.height >= fh, roi.contains(CGPoint(x:x,y:tip.y)) else { continue }
            // The supporting hand and pointing ray bound a central patch of the
            // presumed object. If the classifier fails, retain it so the caller
            // can detect a completely empty/occluded target area.
            let span = min(1.3*fw, 2*max(0.02,abs(x-tip.x)))
            indicatedRegion = [x-span*0.32, 1-tip.y, span*0.64, (tip.y-bottom)*0.82]
            let classify = VNClassifyImageRequest()
            classify.regionOfInterest = roi
            try handler.perform([classify])
            // Whitelist concrete categories a household might hold up for the
            // camera. Generic labels such as person, clothing or room do not count.
            let items: Set<String> = ["toy","figurine","doll","art","painting","drawing","sculpture",
                                      "book","musical_instrument","craft","flower","food","trophy"]
            if let label = classify.results?.first(where: { $0.confidence >= 0.72 && items.contains($0.identifier) }) {
                return ["displayed_object":label.identifier]
            }
        }
    }
    if let indicatedRegion { return ["showcase_region":indicatedRegion] }
    return [:]
}

func detect(_ image: CGImage) throws -> [String:Any] {
    let handler = VNImageRequestHandler(cgImage: image, options: [:])
    let faces = VNDetectFaceRectanglesRequest()
    if let yolo {
        let pose = VNDetectHumanBodyPoseRequest()
        try handler.perform([yolo, faces, pose])
        return ["boxes":try subjectBoxes(yolo), "faces":faceBoxes(faces), "poses":bodyPoints(pose), "source":"YOLO26n / Apple Vision"]
    }
    let people = VNDetectHumanRectanglesRequest()
    people.upperBodyOnly = false
    try handler.perform([people, faces])
    let boxes = (people.results ?? []).filter { $0.confidence >= 0.65 }.prefix(5).map { box($0.boundingBox, $0.confidence) }
    var result: [String:Any] = ["boxes":boxes, "faces":faceBoxes(faces), "source":"macOS Vision"]
    if showcaseOnly, let evidence = try? showcaseEvidence(handler, faces: faces) {
        for (key,value) in evidence { result[key] = value }
    }
    return result
}
func flowImage(_ image: CGImage) throws -> CGImage {
    let width = min(image.width, 320), height = max(1, image.height*width/image.width)
    guard let canvas = CGContext(data: nil, width: width, height: height, bitsPerComponent: 8,
                                 bytesPerRow: 0, space: CGColorSpaceCreateDeviceGray(), bitmapInfo: 0) else {
        throw CocoaError(.fileReadCorruptFile)
    }
    canvas.interpolationQuality = .medium
    canvas.draw(image, in: CGRect(x:0, y:0, width:width, height:height))
    guard let result = canvas.makeImage() else { throw CocoaError(.fileReadCorruptFile) }
    return result
}
func flow(_ first: CGImage, _ second: CGImage) throws -> [String:Any] {
    let origin = try flowImage(first), target = try flowImage(second)
    guard origin.width == target.width, origin.height == target.height else { throw CocoaError(.fileReadCorruptFile) }
    let request = VNGenerateOpticalFlowRequest(targetedCGImage: target, options: [:])
    request.computationAccuracy = .medium
    request.outputPixelFormat = kCVPixelFormatType_TwoComponent32Float
    try VNImageRequestHandler(cgImage: origin).perform([request])
    guard let buffer = request.results?.first?.pixelBuffer else { throw CocoaError(.fileReadCorruptFile) }
    let width = CVPixelBufferGetWidth(buffer), height = CVPixelBufferGetHeight(buffer)
    let stride = CVPixelBufferGetBytesPerRow(buffer)
    CVPixelBufferLockBaseAddress(buffer, .readOnly)
    defer { CVPixelBufferUnlockBaseAddress(buffer, .readOnly) }
    guard let bytes = CVPixelBufferGetBaseAddress(buffer) else { throw CocoaError(.fileReadCorruptFile) }
    var vectors = [[Double]]()
    for y in 1..<20 {
        let py = y*height/20
        let row = bytes.advanced(by: py*stride).assumingMemoryBound(to: Float.self)
        for x in 1..<26 {
            let px = x*width/26
            let dx = row[2*px], dy = row[2*px+1]
            if dx.isFinite, dy.isFinite {
                vectors.append([Double(px)/Double(width), Double(py)/Double(height), Double(dx)/Double(width), Double(dy)/Double(height)])
            }
        }
    }
    return ["vectors":vectors]
}
while let jpeg = packet() {
    let target = flowOnly ? packet() : nil
    autoreleasepool {
        let result: [String:Any]
        do {
            if flowOnly, let target { result = try flow(image(jpeg), image(target)) }
            else if !flowOnly { result = try detect(image(jpeg)) }
            else { throw CocoaError(.fileReadCorruptFile) }
        } catch { result = ["error":"local_vision_failed"] }
        if let json = try? JSONSerialization.data(withJSONObject: result) {
            FileHandle.standardOutput.write(json)
            FileHandle.standardOutput.write(Data([10]))
        }
    }
}
