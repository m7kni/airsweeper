// MeshCoreSniffer v1.2.0 keeps its soft decision helper private to lora.cpp.
// Use it in this translation unit, without the CLI, SDR or application layers.
// The caller owns synchronisation and the SF8 data nibble in the header.
#include "lora.cpp"
#include <cstdio>

int main() {
    const int cr = std::getchar();
    if (cr < 1 || cr > 4) return 1;
    // Each dechirped symbol arrives as 256 native float powers. The difference
    // of the strongest alternatives for a bit is its signed reliability.
    std::array<float, 256> power;
    while (true) {
        std::vector<std::vector<double>> words(8, std::vector<double>(4 + cr));
        for (int j = 0; j < 4 + cr; ++j) {
            auto n = std::fread(power.data(), 1, sizeof(power), stdin);
            if (!n && !j && std::feof(stdin)) return 0;
            if (n != sizeof(power)) return 1;
            float peaks[8][2] = {};
            for (int bin = 0; bin < 256; ++bin) {
                int gray = mc::grayEnc((bin + 255) % 256);
                for (int bit = 0; bit < 8; ++bit) {
                    auto& peak = peaks[bit][(gray >> bit) & 1];
                    peak = std::max(peak, power[bin]);
                }
            }
            for (int bit = 0; bit < 8; ++bit)
                words[(bit + j) % 8][j] = peaks[bit][1] - peaks[bit][0];
        }
        for (const auto& word : words)
            if (std::putchar(mc::softHamDecode(word, cr)) == EOF) return 1;
    }
}
