import AppKit
import CoreImage

let payload = FileHandle.standardInput.readDataToEndOfFile()
let filter = CIFilter(name: "CIQRCodeGenerator")!
filter.setValue(payload, forKey: "inputMessage")
filter.setValue("M", forKey: "inputCorrectionLevel")
if let output = filter.outputImage {
    let scaled = output.transformed(by: CGAffineTransform(scaleX: 6, y: 6))
    let border = scaled.extent.insetBy(dx: -24, dy: -24)
    let white = CIImage(color: CIColor(red: 1, green: 1, blue: 1)).cropped(to: border)
    let image = scaled.composited(over: white)
    if let rendered = CIContext().createCGImage(image, from: border),
       let png = NSBitmapImageRep(cgImage: rendered).representation(using: .png, properties: [:]) {
        FileHandle.standardOutput.write(png)
        exit(0)
    }
}
exit(1)
