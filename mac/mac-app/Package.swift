// swift-tools-version: 5.9
import PackageDescription

let package = Package(
    name: "ComputerCTRLHost",
    platforms: [.macOS(.v13)],
    products: [
        .executable(name: "ComputerCTRLHost", targets: ["ComputerCTRLHost"]),
    ],
    targets: [
        .executableTarget(
            name: "ComputerCTRLHost",
            linkerSettings: [
                .linkedFramework("AppKit"),
                .linkedFramework("ApplicationServices"),
                .linkedFramework("CoreGraphics"),
                .linkedFramework("ImageIO"),
                .linkedFramework("Security"),
                .linkedFramework("UniformTypeIdentifiers"),
            ]
        ),
        .testTarget(
            name: "ComputerCTRLHostTests",
            dependencies: ["ComputerCTRLHost"]
        ),
    ],
    swiftLanguageVersions: [.v5]
)
