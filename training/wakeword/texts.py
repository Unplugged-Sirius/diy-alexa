"""Text prompts for the "STG" wake word: positives, confusable negatives and general speech."""
from __future__ import annotations

# ---------------------------------------------------------------- positives
# Latin-script spellings, read by every voice. TTS engines spell "S T G" letter by letter; the
# phonetic spellings cover the quick Indian-English "es-tee-jee" / "yes-tee-jee" / "yestege".
POSITIVE_LATIN = [
    "S T G", "STG", "S. T. G.", "S, T, G", "S T G.", "S-T-G", "S T G!", "STG?",
    "es tee gee", "ess tee jee", "es tee jee", "esteejee",
    "yes tee gee", "yes tee jee", "yestege",
]
POSITIVE_HEY = ["hey S T G", "hey STG", "Hey, S T G."]

# How Indian-language speakers write the letters S-T-G in their own script (read natively, so the
# vowels/consonants come out the Indian way).
POSITIVE_NATIVE = {
    "hi": ["एस टी जी", "एसटीजी", "यस टी जी", "एस. टी. जी."],
    "mr": ["एस टी जी", "एसटीजी", "एस. टी. जी."],
    "bn": ["এস টি জি", "এসটিজি"],
    "gu": ["એસ ટી જી", "એસટીજી"],
    "kn": ["ಎಸ್ ಟಿ ಜಿ", "ಎಸ್‌ಟಿಜಿ"],
    "ml": ["എസ് ടി ജി", "എസ്ടിജി"],
    "ta": ["எஸ் டி ஜி", "எஸ்டிஜி"],
    "te": ["ఎస్ టి జి", "ఎస్‌టీజీ"],
    "ur": ["ایس ٹی جی", "ایس ٹی جی!"],
}

# ---------------------------------------------------------------- confusable negatives
CONFUSABLE_LATIN = [
    # from the brief
    "yesterday", "estimate", "S T D", "S D G", "E S G", "S P G", "S T B", "esteem", "steady",
    "testing", "yes sir", "it's the G", "S T", "T G", "S", "T", "G", "E",
    # other letter triplets / near misses
    "G S T", "S G T", "T S G", "S T C", "S T P", "S T V", "S T F", "S T K", "S T E", "S T A",
    "S D T", "S B G", "S P D", "E T G", "O T G", "B T G", "S C G", "S H G", "S K G", "S S C",
    "S B I", "I T C", "N T P C", "E S P N", "O T P", "A T M", "S U V", "I I T", "S T D code",
    "S. T.", "T. G.", "S, T", "yes, T", "yes", "es", "tea", "gee", "jee", "ji",
    # words that share sounds
    "esteemed", "stage", "estate", "Estee", "yes, TV", "yes, tea", "yes, Steve", "is that G",
    "it's TG", "statistics", "estimated", "Steve G", "Estonia", "ecstasy", "a steady job",
    "it's easy", "yes please", "testing testing", "just a test", "yes, it's me", "stitch",
    "street", "the S T D booth", "yes, three", "this tea", "yesterday's G", "Shastri ji",
    "Basti ji", "masti ji", "dosti ji", "haan ji", "acha ji", "bas ji", "yes ji", "Alexa",
]
# Hindi-script confusables (read by hi/mr voices)
CONFUSABLE_HINDI = [
    "एसटीडी", "जीएसटी", "इस्तेमाल", "इस्तीफ़ा", "एस्टीमेट", "स्टेज", "ये सही जी", "हाँ जी", "बस जी",
    "शास्त्री जी", "बस्ती जी", "मस्ती जी", "दोस्ती जी", "एसबीआई", "टीजी", "एस", "जी", "टेस्टिंग",
    "एस टी", "टी जी", "एस टी डी", "एस पी जी", "ई एस जी", "अच्छा जी", "नमस्ते जी", "इसे टीवी पर",
]

# ---------------------------------------------------------------- general speech (negatives)
SPEECH_EN = [
    "Play some music in the living room.", "What's the weather going to be like tomorrow?",
    "Set a timer for ten minutes.", "Turn the volume down a little.", "Can you add milk to my shopping list?",
    "What time is it in London right now?", "Remind me to call mom at seven.", "Stop the music.",
    "Who won the cricket match yesterday?", "Tell me a joke.", "How far is the airport from here?",
    "Yesterday I went to the market and bought vegetables.", "Can you estimate how long the drive will take?",
    "The S T D code for Delhi is zero one one.", "I paid eighteen percent G S T on the new phone.",
    "We need a steady internet connection for the meeting.", "Testing, one two three, can you hear me?",
    "Yes sir, the report will be ready by Monday.", "She has a lot of esteem for her teachers.",
    "The E S G score of the company went up this quarter.", "The S P G guards were everywhere.",
    "My S B I account statement came today.", "I'm going to the station to catch the train.",
    "Let's order some pizza tonight.", "Did you watch the new episode last night?",
    "The kids are playing in the garden.", "Please close the door when you leave.",
    "I think it's going to rain this evening.", "The traffic on the highway was terrible today.",
    "Can you help me with my homework?", "What's for dinner?", "The movie starts at nine thirty.",
    "I can't find my keys anywhere.", "Let's go for a walk after lunch.", "Have you seen my phone?",
    "The meeting has been moved to Thursday.", "I'll be there in five minutes.",
    "Turn on the lights in the bedroom.", "How do you make masala chai?", "What's the capital of Australia?",
    "My flight is delayed by two hours.", "The shop closes at eight.", "I love this song!",
    "Could you repeat that please?", "Breaking news: the stock market closed higher today.",
    "Welcome back to the show, tonight we have a very special guest.", "And now, the weather forecast.",
    "In other news, the government announced a new policy on education.",
    "The team scored in the last minute of the game.", "Stay tuned, we'll be right back after the break.",
    "This episode is brought to you by our sponsors.", "Is it the green one or the blue one?",
    "It's the third building on the left.", "Just take the next exit.", "Estimated time of arrival is six fifteen.",
    "I'm testing the new speaker.", "She is a very steady player.", "That's a great estimate.",
    "Yesterday's game was amazing.", "The stage is set for the final.", "He works in real estate.",
    "Statistics show that most people prefer tea.", "What does S T B stand for?", "S D G stands for sustainable development goals.",
    "Can you spell that for me? S, T, D.", "My cousin is studying at I I T.", "The E S P N highlights are on.",
    "Enter the O T P sent to your phone.", "Is there an A T M nearby?", "We bought a new S U V.",
    "Hey, what's up?", "Good morning everyone.", "Thank you so much.", "Okay, sounds good.",
    "No, I don't think so.", "Maybe next time.", "Let me check and get back to you.", "Absolutely, yes.",
    "Wait, what did you just say?", "I'm so tired today.", "Happy birthday!", "See you tomorrow.",
    "The baby is sleeping, please be quiet.", "Can you pass the salt?", "Where did you park the car?",
    "Alexa, what's the weather?", "Okay Google, set an alarm.", "Hey Siri, call dad.",
    "The quick brown fox jumps over the lazy dog.", "It's a beautiful day outside.",
    "Our next stop is Majestic bus station.", "The train to Mumbai leaves from platform six.",
    "Please keep your belongings with you.", "Mind the gap.", "Your order has been shipped.",
    "Press one for English, press two for Hindi.", "The customer care executive will be with you shortly.",
    "Her name is Esther and she lives in Chennai.", "Steve and Jeevan are coming over tonight.",
    "This tea is too sweet.", "Yes, three tickets please.", "Is this seat taken?",
    "Did you finish the assignment?", "We're out of eggs.", "Turn left at the signal.",
    "Let's meet at the coffee shop.", "I'll send you the details on WhatsApp.",
    "My phone battery is almost dead.", "Can you play something by Arijit Singh?",
    "Play the latest Bollywood songs.", "Next song please.", "Pause.", "Resume the music.",
    "How many teaspoons are in a tablespoon?", "What's twelve times fifteen?",
    "Set an alarm for six thirty every weekday.", "Snooze.", "Good night.", "I'm leaving now.",
]

SPEECH_HI = [
    "आज मौसम कैसा रहेगा?", "मुझे कल सुबह छह बजे उठा देना।", "कोई अच्छा सा गाना बजाओ।", "आवाज़ थोड़ी कम करो।",
    "कल हम बाज़ार गए थे और सब्ज़ियाँ खरीदीं।", "क्या आप मेरी मदद कर सकते हैं?", "खाना तैयार है, जल्दी आओ।",
    "मुझे चाय पीनी है।", "बच्चे बाहर खेल रहे हैं।", "आज बहुत गर्मी है।", "ट्रेन दो घंटे लेट है।",
    "मेरा फ़ोन कहाँ है?", "दरवाज़ा बंद कर दो।", "कल ऑफिस में बहुत काम था।", "भाई, तुम कब आ रहे हो?",
    "मम्मी ने खाने पर बुलाया है।", "ये गाना बहुत अच्छा है।", "हाँ जी, मैं अभी आ रहा हूँ।", "नहीं जी, ऐसा नहीं है।",
    "शास्त्री जी आज घर पर नहीं हैं।", "बस्ती में आज मेला लगा है।", "दोस्ती में सब चलता है।",
    "जीएसटी के बाद दाम बढ़ गए हैं।", "एसटीडी कोड क्या है?", "इसका इस्तेमाल कैसे करते हैं?",
    "उन्होंने कल इस्तीफ़ा दे दिया।", "मुझे एक अंदाज़ा बताओ।", "स्टेज पर कौन है?", "टीवी चालू कर दो।",
    "आज की ताज़ा ख़बरें।", "प्रधानमंत्री ने आज एक नई योजना की घोषणा की।", "भारत ने मैच जीत लिया!",
    "मौसम विभाग ने बारिश की चेतावनी दी है।", "अगला गाना लगाओ।", "गाना रोक दो।", "आज क्या तारीख है?",
    "मुझे भूख लगी है।", "चलो घूमने चलते हैं।", "बहुत बढ़िया!", "धन्यवाद, आपका दिन शुभ हो।",
    "सुनो, ज़रा इधर आना।", "पानी गरम है क्या?", "आज रात को खिचड़ी बनाएँगे।", "कल छुट्टी है।",
    "बेटा, होमवर्क कर लिया?", "अरे वाह, क्या बात है!", "मैं थोड़ी देर में फ़ोन करता हूँ।",
    "दिल्ली से मुंबई की फ्लाइट कितने बजे है?", "मेरी शॉपिंग लिस्ट में दूध जोड़ दो।", "टाइमर दस मिनट का लगाओ।",
    "ये सही जी, बिल्कुल सही।", "मस्ती करो लेकिन पढ़ाई भी करो।", "इसे टीवी पर देखेंगे।",
    "अच्छा जी, फिर मिलते हैं।", "नमस्ते जी, कैसे हैं आप?", "आज टेस्टिंग चल रही है।",
]

SPEECH_HINGLISH = [
    "Yaar, aaj bahut traffic tha.", "Kal movie dekhne chalein?", "Mummy, khana ready hai kya?",
    "Bhai, tu kab aa raha hai?", "Arre, gaana thoda loud karo.", "Aaj office mein bahut kaam tha.",
    "Chalo, chai peete hain.", "Mera phone kahan hai yaar?", "Haan ji, main aa raha hoon.",
    "Nahi ji, abhi nahi.", "Kya scene hai aaj raat ka?", "Ek dum mast song hai ye.",
    "Shastri ji ke ghar party hai.", "Basti ji ne bulaya tha.", "Dosti mein no sorry, no thank you.",
    "G S T ke baad sab mehenga ho gaya.", "S T D booth ab kahin nahi dikhte.", "Uska istemaal kaise karte hain?",
    "Yesterday ka match dekha? Kya game tha!", "Estimate bhej do, phir decide karenge.",
    "Testing chal rahi hai, thoda wait karo.", "Yes sir, kaam ho jayega.", "Accha ji, theek hai.",
    "Kal subah jaldi uthna hai.", "Beta, homework kar liya?", "Aaj dinner mein kya hai?",
    "Arijit Singh ka koi gaana lagao.", "Volume kam karo please.", "Bas ji, ho gaya.",
    "Masti ji, aaj toh party hai!", "Yes ji, bilkul.", "Ye toh steady chal raha hai.",
]
