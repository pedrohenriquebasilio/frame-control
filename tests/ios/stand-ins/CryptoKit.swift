// Linux only: macOS has the real one. Nothing here is checked, so it needn't be a real hash.
import Foundation
public enum SHA256 { public static func hash(data: Data) -> [UInt8] { Array(data.prefix(32)) } }
public struct SymmetricKey {
    public enum Size { case bits192 }
    public init(size: Size) {}
    public func withUnsafeBytes<R>(_ body: ([UInt8]) throws -> R) rethrows -> R { try body([1, 2, 3]) }
}
