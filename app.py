# app.py (replace your existing file)
import os, json, time, re
from pathlib import Path
from flask import Flask, request, render_template, jsonify, send_from_directory
import requests
from dotenv import load_dotenv

load_dotenv()

IBM_API_KEY = os.getenv("IBM_API_KEY")
IBM_INSTANCE_URL = os.getenv("IBM_INSTANCE_URL")  # e.g. https://eu-de.ml.cloud.ibm.com
UPLOAD_DIR = Path("uploads")
UPLOAD_DIR.mkdir(exist_ok=True)

app = Flask(__name__, static_folder="static", template_folder="templates")
app.config['UPLOAD_FOLDER'] = str(UPLOAD_DIR)

# load small DB
with open("food_db.json", "r") as f:
    FOOD_DB = json.load(f)

# get iam token
def get_iam_token():
    if not IBM_API_KEY:
        return None
    try:
        r = requests.post(
            "https://iam.cloud.ibm.com/identity/token",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data={
                "grant_type": "urn:ibm:params:oauth:grant-type:apikey",
                "apikey": IBM_API_KEY
            },
            timeout=10
        )
        r.raise_for_status()
        return r.json().get("access_token")
    except Exception as e:
        print("iam token error:", e)
        return None

def call_watsonx_generate(prompt):
    token = get_iam_token()
    if not token:
        raise RuntimeError("no iam token available (check IBM_API_KEY)")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    payload = {"input": prompt, "max_output_tokens": 500}
    url = IBM_INSTANCE_URL.rstrip("/") + "/v1/generate"
    r = requests.post(url, json=payload, headers=headers, timeout=30)
    r.raise_for_status()
    return r.json()

def extract_json_from_text(text):
    """try to find the first JSON object in text and return parsed dict or None"""
    if not text or not isinstance(text, str):
        return None
    # greedy-ish: find the first {...} or [ ... ] block
    m = re.search(r'(\{(?:[^{}]|(?R))*\})', text, flags=re.S)
    if not m:
        m = re.search(r'(\[(?:[^\[\]]|(?R))*\])', text, flags=re.S)
    if not m:
        # fallback: try to find last '{' to last '}' slice
        try:
            start = text.index('{')
            end = text.rindex('}') + 1
            snippet = text[start:end]
            return json.loads(snippet)
        except Exception:
            return None
    try:
        return json.loads(m.group(1))
    except Exception:
        # sometimes model uses single quotes — replace with double quotes and try
        try:
            s = m.group(1).replace("'", '"')
            return json.loads(s)
        except Exception:
            return None

def parse_watsonx_response(resp):
    """
    try common places where model text might be in watsonx response.
    returns dict with key 'meals' if successful, else None
    """
    # try common patterns
    # 1) if server returned a top-level text
    if isinstance(resp, dict):
        # check for direct fields
        for k in ("output", "text", "generated_text", "result", "content", "output_text"):
            v = resp.get(k)
            if isinstance(v, str):
                parsed = extract_json_from_text(v)
                if parsed and "meals" in parsed:
                    return parsed
        # sometimes it's in choices -> text
        choices = resp.get("choices") or resp.get("outputs") or resp.get("generations")
        if isinstance(choices, list) and choices:
            for c in choices:
                # c may contain 'text' or 'output_text' or 'content'
                for key in ("text","output_text","content"):
                    t = c.get(key)
                    if isinstance(t, str):
                        parsed = extract_json_from_text(t)
                        if parsed and "meals" in parsed:
                            return parsed
                # also check if c is a dict with nested content
                if isinstance(c, dict):
                    # flatten strings in dict
                    for val in c.values():
                        if isinstance(val, str):
                            parsed = extract_json_from_text(val)
                            if parsed and "meals" in parsed:
                                return parsed
    # nothing worked
    return None

# local fallback generator
def local_generate(goals, prefs, cal_target, uploaded_filename=None, notes=""):
    meals = []
    meals.append({"name":"breakfast","items":["oats","banana"],"cal":int(FOOD_DB["oats"]["cal"]*0.3 + FOOD_DB["banana"]["cal"]),"protein":15,"carbs":60,"fat":5,"swap":"swap banana for almonds","explain":"quick carbs + fibre"})
    meals.append({"name":"morning snack","items":["almonds"],"cal":int(FOOD_DB["almonds"]["cal"]*0.1),"protein":5,"carbs":5,"fat":8,"swap":"swap with fruit","explain":"healthy fats"})
    meals.append({"name":"lunch","items":["rice","dal","spinach"],"cal":350,"protein":20,"carbs":60,"fat":6,"swap":"swap rice for quinoa","explain":"balanced carbs+protein"})
    meals.append({"name":"evening snack","items":["banana"],"cal":FOOD_DB["banana"]["cal"],"protein":1,"carbs":23,"fat":0.3,"swap":"greek yogurt","explain":"light energy"})
    meals.append({"name":"dinner","items":["chicken_breast","broccoli","potato"],"cal":500,"protein":35,"carbs":40,"fat":10,"swap":"paneer for vegetarian","explain":"high protein + veg"})
    return {"source":"local","meals":meals,"notes":notes}

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/uploads/<path:filename>")
def uploaded_file(filename):
    return send_from_directory(app.config['UPLOAD_FOLDER'], filename)

@app.route("/plan", methods=["POST"])
def plan():
    data = request.form
    goals = data.get("goals","maintain")
    prefs = data.get("prefs","")
    cal = data.get("cal","")
    medical = data.get("medical","")
    cuisine = data.get("cuisine","")
    img_file = request.files.get("photo")
    uploaded_filename = None
    if img_file and img_file.filename:
        ts = int(time.time())
        fn = f"{ts}_{img_file.filename}"
        path = UPLOAD_DIR.joinpath(fn)
        img_file.save(path)
        uploaded_filename = fn

    prompt = f"""You are a registered nutritionist. create a 1-day personalized meal plan (breakfast, lunch, dinner, 2 snacks) tailored to:
- goals: {goals}
- medical conditions: {medical}
- dietary preferences/allergies: {prefs}
- cuisine preference: {cuisine}
- calorie target: {cal or 'none specified'}
- available foods (small DB): {list(FOOD_DB.keys())}
If an image was uploaded, mention the image labels if possible: {uploaded_filename or 'no image'}.
For each meal return: name, items (list), approximate calories (cal), protein, carbs, fat, one swap option (swap), and a one-line explanation (explain).
Return ONLY valid JSON that exactly matches this schema:
{{"meals":[{{"name":string,"items":[string],"cal":number,"protein":number,"carbs":number,"fat":number,"swap":string,"explain":string}}]}}
"""

    # call watsonx if possible
    try:
        if IBM_API_KEY and IBM_INSTANCE_URL:
            resp = call_watsonx_generate(prompt)
            parsed = parse_watsonx_response(resp)
            if parsed:
                return jsonify({"source":"watsonx","meals":parsed.get("meals")})
            else:
                # try to get text inside resp and parse
                if isinstance(resp, dict):
                    # stringify common nested text fields and try
                    candidate_texts = []
                    for k in ("output","text","generated_text","result","content","output_text"):
                        v = resp.get(k)
                        if isinstance(v, str):
                            candidate_texts.append(v)
                    # flatten choices/outputs
                    for key in ("choices","outputs","generations"):
                        arr = resp.get(key)
                        if isinstance(arr, list):
                            for it in arr:
                                if isinstance(it, dict):
                                    for val in it.values():
                                        if isinstance(val, str):
                                            candidate_texts.append(val)
                                elif isinstance(it, str):
                                    candidate_texts.append(it)
                    for t in candidate_texts:
                        parsed = extract_json_from_text(t)
                        if parsed and "meals" in parsed:
                            return jsonify({"source":"watsonx","meals":parsed.get("meals")})
                # fallback if nothing parses
                return jsonify(local_generate(goals,prefs,cal,uploaded_filename,notes="watsonx returned unparsable output"))
        else:
            raise RuntimeError("API key / URL not set")
    except Exception as ex:
        print("watsonx call failed:", ex)
        fallback = local_generate(goals,prefs,cal,uploaded_filename,notes=str(ex))
        return jsonify(fallback)

@app.route("/feedback", methods=["POST"])
def feedback():
    payload = request.json or {}
    fb_file = Path("feedback.json")
    old = []
    if fb_file.exists():
        try:
            old = json.loads(fb_file.read_text())
        except Exception:
            old = []
    old.append({"time":int(time.time()), "entry": payload})
    fb_file.write_text(json.dumps(old, indent=2))
    return jsonify({"status":"ok"})

if __name__ == "__main__":
    app.run(debug=True)
