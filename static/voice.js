// ======================================
// SMART PARKING - VOICE ANNOUNCEMENT
// ======================================

function speak(message) {

    if (!("speechSynthesis" in window)) {
        console.log("Voice is not supported.");
        return;
    }

    window.speechSynthesis.cancel();

    const speech = new SpeechSynthesisUtterance(message);

    speech.lang = "en-IN";
    speech.rate = 0.9;
    speech.pitch = 1;
    speech.volume = 1;

    window.speechSynthesis.speak(speech);
}


// ======================================
// READ FLASK FLASH MESSAGES
// ======================================

document.addEventListener("DOMContentLoaded", function () {

    const messages = document.querySelectorAll(".message");

    messages.forEach(function (item) {

        const message = item.textContent.trim();

        if (message) {
            speak(message);
        }

    });

});