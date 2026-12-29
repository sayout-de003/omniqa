import SwiftUI

/// A small app for OmniQA's own tests. "Crash" ends it on purpose.
@main
struct SampleApp: App {
    var body: some Scene { WindowGroup { NavigationStack { Greeter() } } }
}

struct Greeter: View {
    @State private var name = ""
    @State private var greeting = ""

    var body: some View {
        VStack(spacing: 24) {
            TextField("Your name", text: $name).autocorrectionDisabled().accessibilityIdentifier("name")
            Button("Greet") { greeting = "Hello \(name)" }
            Button("Crash") { fatalError("The deliberate crash of the sample app") }
            NavigationLink("Settings") { Text("Dark mode").navigationTitle("App settings") }
            Text(greeting)
        }
        .padding()
        .navigationTitle("Greeter")
    }
}
