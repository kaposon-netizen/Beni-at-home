// Direct macOS Bluetooth control for a Godox LT1. No Android runtime required.
// Usage: swift tools/godox_lt1.swift <manufacturer-id> <material-number 0...9>
import Foundation
import CoreBluetooth
import CoreText
import CoreGraphics

guard [3,4].contains(CommandLine.arguments.count),
      let material = UInt8(CommandLine.arguments[2]), material < 10 else {
    print("Expected manufacturer identifier (12 hex digits) and material number 0...9")
    exit(2)
}
let target = CommandLine.arguments[1].uppercased()
guard target.range(of: "^[0-9A-F]{12}$", options: .regularExpression) != nil else { exit(2) }

func hex(_ data: Data) -> String {
    data.map { String(format: "%02X", $0) }.joined()
}
func envelope(_ body: [UInt8]) -> Data {
    var bytes: [UInt8] = [0xBB, UInt8(body.count + 3)] + body
    var crc: UInt8 = 0
    for byte in bytes {
        crc ^= byte
        for _ in 0..<8 { crc = (crc >> 1) ^ (crc & 1 == 1 ? 0x8C : 0) }
    }
    bytes.append(crc)
    return Data(bytes)
}
func packet(material: UInt8, write: Bool) -> Data {
    envelope([5,1,write ? 1 : 0,2,2,write ? material : 255])
}

// Each input frame is row-major RGB888. The device stores four padded batches per frame.
func upload(_ raw: Data, slot: UInt8) -> [Data] {
    let count = raw.count / 588
    var packets = [Data]()
    var sum: UInt32 = 0
    for frame in 0..<count {
        for batch in 0..<4 {
            var body: [UInt8] = [5,1,1,175,1,slot,count == 1 ? 0 : 1,12,UInt8(count),UInt8(frame),UInt8(batch)]
            for offset in 0..<168 {
                let index = batch * 168 + offset
                let color = index < 588 ? UInt8((Int(raw[frame * 588 + index]) * 6 + 127) / 255) : 0
                body.append(color)
                sum += UInt32(color)
            }
            packets.append(envelope(body))
        }
    }
    let checksum = (0..<4).map { UInt8(truncatingIfNeeded: sum >> ($0 * 8)) }
    packets.append(envelope([5,1,1,6,128,slot] + checksum))
    return packets
}
func pattern(index:Int) -> [Data] {
    var rgb = Data(repeating:0,count:588)
    for y in 0..<14 {
        for x in 0..<14 where (y == 6 || y == 7 || abs(y-6) + abs(x-8) < 5) && x < 13 {
            rgb[(y*14+x)*3 + index%3] = 230
        }
    }
    return upload(rgb,slot:9)
}
// Draw one short page in the Mac system Chinese font, then send its RGB pixels.
func textPage(_ text:String) -> Data? {
    var rgba = [UInt8](repeating:0,count:14*14*4)
    guard let ctx = CGContext(data:&rgba,width:14,height:14,bitsPerComponent:8,bytesPerRow:56,
          space:CGColorSpaceCreateDeviceRGB(),bitmapInfo:CGImageAlphaInfo.noneSkipLast.rawValue) else { return nil }
    let font = CTFontCreateWithName("STHeitiSC-Medium" as CFString,13,nil)
    let attrs:[NSAttributedString.Key:Any] = [
        NSAttributedString.Key(kCTFontAttributeName as String):font,
        NSAttributedString.Key(kCTForegroundColorAttributeName as String):CGColor(gray:1,alpha:1)]
    let line = CTLineCreateWithAttributedString(NSAttributedString(string:text,attributes:attrs))
    let bounds = CTLineGetBoundsWithOptions(line,[.useGlyphPathBounds])
    guard !bounds.isNull, bounds.width > 0, bounds.height > 0 else {return nil}
    let scale = min(1,14 / bounds.width,14 / bounds.height)
    ctx.translateBy(x:(14-bounds.width*scale)/2,y:(14-bounds.height*scale)/2)
    ctx.scaleBy(x:scale,y:scale)
    ctx.textPosition = CGPoint(x:-bounds.minX,y:-bounds.minY)
    CTLineDraw(line,ctx)
    var rgb = Data()
    for i in stride(from:0,to:rgba.count,by:4) {rgb.append(contentsOf:rgba[i..<i+3])}
    return rgb
}
func symbolPage(_ name:String) -> Data {
    var rgb = Data(repeating:0,count:588)
    if name == "blank" { return rgb }
    for y in 1..<13 {
        for x in 1..<13 {
            if name == "exclamation" {
                if (6...7).contains(x) && ((2...8).contains(y) || (10...11).contains(y)) {
                    rgb[(y*14+x)*3] = 255
                    rgb[(y*14+x)*3+1] = 175
                }
                continue
            }
            if name == "question" {
                let rows = ["011110","110011","000011","000110","001100","001100","000000","001100","001100"]
                if (4...9).contains(x), (2...10).contains(y), Array(rows[y-2].utf8)[x-4] == 49 {
                    rgb[(y*14+x)*3+1] = 205
                    rgb[(y*14+x)*3+2] = 255
                }
                continue
            }
            let check = name == "check"
            let lit = check ? abs(y-(x<5 ? x+5 : 14-x))<=1 : min(abs(x-y),abs(13-x-y))<=1
            if lit {rgb[(y*14+x)*3+(check ? 1 : 0)] = 255}
        }
    }
    return rgb
}
func nowMs() -> Double { ProcessInfo.processInfo.systemUptime * 1000 }
final class Lamp: NSObject, CBCentralManagerDelegate, CBPeripheralDelegate {
    var manager: CBCentralManager!
    var peripheral: CBPeripheral?
    var material: UInt8 = 0
    var persistent = false
    var channel: CBCharacteristic?
    func command(_ line:String) {
        guard let p = peripheral, let ch = channel, p.state == .connected else { exit(1) }
        if line == "stop" { manager.cancelPeripheralConnection(p); exit(0) }
        let parts = line.split(separator:" ")
        guard parts.count >= 1, let slot = UInt8(parts[0]), slot < 10 else { exit(2) }
        material = slot
        frames = []
        if parts.count == 3, parts[1] == "text", (7...9).contains(slot) {
            guard let bytes = Data(base64Encoded:String(parts[2])),
                  let text = String(data:bytes,encoding:.utf8), let raw = textPage(text) else {exit(2)}
            frames = upload(raw,slot:slot)
        } else if parts.count == 2 && ["check","cross","question","exclamation","blank"].contains(parts[1]) {
            frames = upload(symbolPage(String(parts[1])),slot:slot)
        } else if parts.count == 2 {
            guard slot == 9, let raw = Data(base64Encoded:String(parts[1])),
                  (588...5880).contains(raw.count), raw.count % 588 == 0 else { exit(2) }
            frames = upload(raw,slot:slot)
        }
        next = 0
        submitted = false
        sendNext(p,ch)
    }
    func centralManager(_ c:CBCentralManager,didDisconnectPeripheral p:CBPeripheral,error:Error?) {
        if persistent { exit(1) }
    }
    var submitted = false
    var frames = [Data]()
    var outstanding = 0
    var retries = 0
    func monitor(_ p:CBPeripheral,_ ch:CBCharacteristic,_ value:Data) {
        outstanding += 1
        let ticket = outstanding
        DispatchQueue.main.asyncAfter(deadline:.now()+0.65) {
            guard ticket == self.outstanding, !self.submitted, p.state == .connected else { return }
            guard self.retries < 2 else { exit(1) }
            self.retries += 1
            if p.canSendWriteWithoutResponse { p.writeValue(value,for:ch,type:.withoutResponse) }
            self.monitor(p,ch,value)
        }
    }
    var next = 0
    let started = nowMs()
    var uploadStarted = 0.0
    var benchmark = false
    var completed = 0
    func mark(_ stage:String) { print(String(format:"%@ %.2f ms",stage,nowMs()-started)) }
    func sendNext(_ p: CBPeripheral, _ ch: CBCharacteristic) {
        guard p.state == .connected else { return }
        if next == 0 { uploadStarted = nowMs() }
        if next < frames.count && p.canSendWriteWithoutResponse {
            let value = frames[next]
            guard value.count <= p.maximumWriteValueLength(for:.withoutResponse) else { return }
            p.writeValue(value, for:ch, type:.withoutResponse)
            next += 1
            retries = 0
            monitor(p,ch,value)
            return
        } else if next == frames.count && p.canSendWriteWithoutResponse {
            p.writeValue(packet(material:material,write:true),for:ch,type:.withoutResponse)
            submitted = true
            print("Submitted material")
            fflush(stdout)
            mark("switch")
            print(String(format:"upload_to_switch %.2f ms",nowMs()-uploadStarted))
            completed += 1
            if benchmark && completed < 5 {
                DispatchQueue.main.asyncAfter(deadline:.now()+0.5) {
                    let t = nowMs()
                    self.frames = pattern(index:self.completed)
                    print(String(format:"render_encode %.3f ms",nowMs()-t))
                    self.next = 0
                    self.submitted = false
                    self.sendNext(p,ch)
                }
            }
            return
        }
        waitingForCredit = true
    }
    var waitingForCredit = false
    func peripheralIsReady(toSendWriteWithoutResponse p: CBPeripheral) {
        guard waitingForCredit, let ch = channel else { return }
        waitingForCredit = false
        sendNext(p,ch)
    }
    func centralManagerDidUpdateState(_ c: CBCentralManager) {
        if persistent && [.poweredOff,.unauthorized,.unsupported].contains(c.state) { exit(1) }
        if c.state == .poweredOn { c.scanForPeripherals(withServices: nil, options:[CBCentralManagerScanOptionAllowDuplicatesKey:true]) }
    }
    func centralManager(_ c: CBCentralManager, didDiscover p: CBPeripheral,
                        advertisementData ad: [String:Any], rssi: NSNumber) {
        guard peripheral == nil, let data = ad[CBAdvertisementDataManufacturerDataKey] as? Data,
              hex(data.prefix(6)) == target else { return }
        mark("discovered")
        peripheral = p
        p.delegate = self
        c.stopScan()
        c.connect(p)
    }
    func centralManager(_ c: CBCentralManager, didConnect p: CBPeripheral) {
        mark("connected")
        p.discoverServices([CBUUID(string:"FFF0")])
    }
    func peripheral(_ p: CBPeripheral, didDiscoverServices error: Error?) {
        print("Services",p.services?.map{$0.uuid.uuidString} ?? [])
        guard let service = p.services?.first, error == nil else { return }
        p.discoverCharacteristics([CBUUID(string:"FFF3")], for: service)
    }
    func peripheral(_ p: CBPeripheral, didDiscoverCharacteristicsFor service: CBService, error: Error?) {
        print("Characteristics",service.characteristics?.map{$0.uuid.uuidString} ?? [])
        guard error == nil, let ch = service.characteristics?.first,
              ch.properties.contains(.notify), ch.properties.contains(.writeWithoutResponse) else { return }
        p.setNotifyValue(true, for: ch)
    }
    func peripheral(_ p: CBPeripheral, didUpdateNotificationStateFor ch: CBCharacteristic, error: Error?) {
        print("Notify",ch.isNotifying,error?.localizedDescription ?? "")
        guard error == nil, ch.isNotifying, !submitted, p.canSendWriteWithoutResponse else { return }
        channel = ch
        if persistent { print("READY"); fflush(stdout); return }
        if !frames.isEmpty { sendNext(p,ch); return }
        p.writeValue(packet(material:self.material, write:true), for:ch, type:.withoutResponse)
        submitted = true
        print("Submitted material")
        DispatchQueue.main.asyncAfter(deadline:.now()+0.7) {
            if p.state == .connected && p.canSendWriteWithoutResponse {
                p.writeValue(packet(material:self.material, write:false), for:ch, type:.withoutResponse)
            }
        }
    }
    func peripheral(_ p: CBPeripheral, didUpdateValueFor ch: CBCharacteristic, error: Error?) {
        guard let value = ch.value, error == nil else { return }
        print("LT1 notification",hex(value))
        guard !submitted, next > 0, next <= frames.count, value.count >= 10,
              Int(value[1]) == value.count, value[0] == 0xBB,
              value[2...4].elementsEqual([5,1,1]) else { return }
        guard value[value.count-2] == 1 else { return }
        let sent = frames[next-1]
        if sent[6] == 1 {
            guard value.count == 15, value[5] == 8, value[6...7].elementsEqual(sent[6...7]),
                  value[11...12].elementsEqual(sent[11...12]) else { return }
        } else {
            guard next == frames.count, value.count == 10, value[5] == 3, value[6] == 128, value[7] == material else { return }
            print("Verified pixels"); mark("checksum_ack")
        }
        outstanding += 1
        sendNext(p,ch)
    }
}
let lamp = Lamp()
lamp.material = material
if CommandLine.arguments.count == 4 && !["--profile","--session"].contains(CommandLine.arguments.last ?? "") {
    lamp.benchmark = CommandLine.arguments[3] == "--benchmark"
    guard (CommandLine.arguments[3] == "--rgb" || lamp.benchmark), material == 9 else { exit(2) }
    let raw = FileHandle.standardInput.readDataToEndOfFile()
    guard (588...5880).contains(raw.count), raw.count % 588 == 0 else { exit(2) }
    lamp.frames = upload(raw, slot: material)
}
if CommandLine.arguments.last == "--profile" {
    var samples = [Double]()
    var total = 0
    for i in 0..<1000 {
        let start = nowMs()
        let packets = pattern(index:i)
        samples.append(nowMs()-start)
        total += Int(packets[0].last!)
    }
    samples.sort()
    print(String(format:"render+encode n=1000 median %.4f ms p95 %.4f ms guard %d",samples[500],samples[950],total))
    exit(0)
}
lamp.persistent = CommandLine.arguments.last == "--session"
lamp.manager = CBCentralManager(delegate:lamp,queue:nil)
if lamp.persistent {
    DispatchQueue.global().async {
        while let line = readLine() {
            DispatchQueue.main.async { lamp.command(line) }
        }
        DispatchQueue.main.async { exit(0) }
    }
    RunLoop.main.run()
}
let deadline = Date().addingTimeInterval(16)
while Date() < deadline && !(lamp.submitted && lamp.completed >= (lamp.benchmark ? 5 : 1)) {
    RunLoop.main.run(until:Date().addingTimeInterval(0.02))
}
RunLoop.main.run(until:Date().addingTimeInterval(0.2))
if let p = lamp.peripheral { lamp.manager.cancelPeripheralConnection(p) }
if !lamp.submitted || (lamp.benchmark && lamp.completed != 5) { print("No material command submitted"); exit(1) }
