import CoreGraphics
import Foundation

#if os(macOS)
import AppKit

func platformImage(width: Int, height: Int, bitmap: NSBitmapImageRep?) -> NSImage {
    let image = NSImage(size: NSSize(width: width, height: height))
    if let bitmap { image.addRepresentation(bitmap) }
    return image
}

func platformImageStrip(images: [NSImage], side: Int) -> NSImage? {
    guard let strip = NSBitmapImageRep(
        bitmapDataPlanes: nil, pixelsWide: side * images.count, pixelsHigh: side,
        bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
        colorSpaceName: .deviceRGB, bytesPerRow: side * images.count * 4, bitsPerPixel: 32
    ), let context = NSGraphicsContext(bitmapImageRep: strip) else { return nil }
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = context
    for (index, image) in images.enumerated() {
        image.draw(in: NSRect(x: index * side, y: 0, width: side, height: side))
    }
    NSGraphicsContext.restoreGraphicsState()
    return platformImage(width: side * images.count, height: side, bitmap: strip)
}

func platformImage(cgImage: CGImage, matching original: NSImage) -> NSImage {
    NSImage(cgImage: cgImage, size: original.size)
}
#else
import UIKit

typealias NSColor = UIColor
typealias NSImage = UIImage
typealias NSBezierPath = UIBezierPath
typealias NSPoint = CGPoint

struct NSColorSpaceName: Equatable {
    let rawValue: String
    static let deviceRGB = NSColorSpaceName(rawValue: "deviceRGB")
}

extension UIColor {
    enum ColorSpace {
        case deviceRGB
        case genericGray
    }

    convenience init(calibratedRed red: CGFloat, green: CGFloat, blue: CGFloat, alpha: CGFloat) {
        self.init(red: red, green: green, blue: blue, alpha: alpha)
    }

    convenience init(calibratedWhite white: CGFloat, alpha: CGFloat) {
        self.init(white: white, alpha: alpha)
    }

    func usingColorSpace(_ space: ColorSpace) -> UIColor? { self }

    private var components: (red: CGFloat, green: CGFloat, blue: CGFloat, white: CGFloat) {
        var red: CGFloat = 0, green: CGFloat = 0, blue: CGFloat = 0, alpha: CGFloat = 0
        if getRed(&red, green: &green, blue: &blue, alpha: &alpha) {
            return (red, green, blue, 0.2126 * red + 0.7152 * green + 0.0722 * blue)
        }
        var white: CGFloat = 0
        getWhite(&white, alpha: &alpha)
        return (white, white, white, white)
    }

    var redComponent: CGFloat { components.red }
    var greenComponent: CGFloat { components.green }
    var blueComponent: CGFloat { components.blue }
    var whiteComponent: CGFloat { components.white }
}

extension UIImage {
    var tiffRepresentation: Data? { pngData() }
}

extension UIBezierPath {
    enum Element {
        case moveTo
        case lineTo
        case curveTo
        case closePath
    }

    func line(to point: CGPoint) { addLine(to: point) }

    private var tableElements: [(kind: Element, points: [CGPoint])] {
        var elements: [(Element, [CGPoint])] = []
        cgPath.applyWithBlock { pointer in
            let element = pointer.pointee
            let count: Int
            switch element.type {
            case .moveToPoint, .addLineToPoint: count = 1
            case .addQuadCurveToPoint: count = 2
            case .addCurveToPoint: count = 3
            case .closeSubpath: count = 0
            @unknown default: count = 0
            }
            let points = Array(UnsafeBufferPointer(start: element.points, count: count))
            switch element.type {
            case .moveToPoint: elements.append((.moveTo, points))
            case .addLineToPoint: elements.append((.lineTo, points))
            case .addQuadCurveToPoint, .addCurveToPoint: elements.append((.curveTo, points))
            case .closeSubpath: elements.append((.closePath, []))
            @unknown default: break
            }
        }
        return elements
    }

    var elementCount: Int { tableElements.count }

    func element(at index: Int, associatedPoints points: UnsafeMutablePointer<CGPoint>) -> Element {
        let element = tableElements[index]
        for (offset, point) in element.points.enumerated() { points[offset] = point }
        return element.kind
    }
}

final class NSBitmapImageRep {
    let pixelsWide: Int
    let pixelsHigh: Int
    private let pixels: UnsafeMutablePointer<UInt8>

    init?(bitmapDataPlanes: UnsafeMutablePointer<UnsafeMutablePointer<UInt8>?>?,
         pixelsWide: Int, pixelsHigh: Int, bitsPerSample: Int, samplesPerPixel: Int,
         hasAlpha: Bool, isPlanar: Bool, colorSpaceName: NSColorSpaceName,
         bytesPerRow: Int, bitsPerPixel: Int) {
        guard pixelsWide > 0, pixelsHigh > 0, bitsPerSample == 8, samplesPerPixel == 4,
              hasAlpha, !isPlanar, bytesPerRow == pixelsWide * 4, bitsPerPixel == 32 else { return nil }
        self.pixelsWide = pixelsWide
        self.pixelsHigh = pixelsHigh
        pixels = .allocate(capacity: bytesPerRow * pixelsHigh)
        pixels.initialize(repeating: 0, count: bytesPerRow * pixelsHigh)
    }

    init?(data: Data) {
        guard let image = UIImage(data: data), let source = image.cgImage else { return nil }
        pixelsWide = source.width
        pixelsHigh = source.height
        pixels = .allocate(capacity: pixelsWide * pixelsHigh * 4)
        pixels.initialize(repeating: 0, count: pixelsWide * pixelsHigh * 4)
        guard let context = CGContext(data: pixels, width: pixelsWide, height: pixelsHigh,
                                      bitsPerComponent: 8, bytesPerRow: pixelsWide * 4,
                                      space: CGColorSpaceCreateDeviceRGB(),
                                      bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
                                        | CGBitmapInfo.byteOrder32Big.rawValue) else { return nil }
        context.draw(source, in: CGRect(x: 0, y: 0, width: pixelsWide, height: pixelsHigh))
    }

    deinit { pixels.deallocate() }

    var bitmapData: UnsafeMutablePointer<UInt8>? { pixels }

    var cgImage: CGImage? {
        let data = Data(bytes: pixels, count: pixelsWide * pixelsHigh * 4) as CFData
        guard let provider = CGDataProvider(data: data) else { return nil }
        return CGImage(width: pixelsWide, height: pixelsHigh, bitsPerComponent: 8, bitsPerPixel: 32,
                       bytesPerRow: pixelsWide * 4, space: CGColorSpaceCreateDeviceRGB(),
                       bitmapInfo: CGBitmapInfo(rawValue: CGImageAlphaInfo.premultipliedLast.rawValue
                                                | CGBitmapInfo.byteOrder32Big.rawValue),
                       provider: provider, decode: nil, shouldInterpolate: true, intent: .defaultIntent)
    }

    func colorAt(x: Int, y: Int) -> UIColor? {
        guard x >= 0, x < pixelsWide, y >= 0, y < pixelsHigh else { return nil }
        let index = (y * pixelsWide + x) * 4
        return UIColor(red: CGFloat(pixels[index]) / 255,
                       green: CGFloat(pixels[index + 1]) / 255,
                       blue: CGFloat(pixels[index + 2]) / 255,
                       alpha: CGFloat(pixels[index + 3]) / 255)
    }
}

func platformImage(width: Int, height: Int, bitmap: NSBitmapImageRep?) -> NSImage {
    guard let image = bitmap?.cgImage else { return NSImage() }
    return NSImage(cgImage: image)
}

func platformImage(cgImage: CGImage, matching original: NSImage) -> NSImage {
    NSImage(cgImage: cgImage)
}

func platformImageStrip(images: [NSImage], side: Int) -> NSImage? {
    let size = CGSize(width: side * images.count, height: side)
    return UIGraphicsImageRenderer(size: size).image { _ in
        for (index, image) in images.enumerated() {
            image.draw(in: CGRect(x: index * side, y: 0, width: side, height: side))
        }
    }
}
#endif
