// Enumerate Japanese speech voices with full identifiers and quality tier.
// AVSpeechSynthesisVoice.quality: 1 = default (compact), 2 = enhanced,
// 3 = premium (neural). Also lists NSSpeechSynthesizer voice identifiers.
import AVFoundation
import AppKit

for voice in AVSpeechSynthesisVoice.speechVoices() where voice.language.hasPrefix("ja") {
    print("AVVOICE id=\(voice.identifier) name=\(voice.name) lang=\(voice.language) quality=\(voice.quality.rawValue)")
}
for id in NSSpeechSynthesizer.availableVoices {
    let attrs = NSSpeechSynthesizer.attributes(forVoice: id)
    let lang = attrs[.localeIdentifier] as? String ?? ""
    if lang.hasPrefix("ja") || id.rawValue.lowercased().contains("kyoko")
        || id.rawValue.lowercased().contains("otoya") {
        let name = attrs[.name] as? String ?? ""
        print("NSVOICE id=\(id.rawValue) name=\(name) lang=\(lang)")
    }
}
